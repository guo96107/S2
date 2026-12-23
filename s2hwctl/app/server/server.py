#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
S2 硬件控制台 —— HTTP 服务（仅用 Python 标准库）

路由
----
GET  /                     静态页面
GET  /api/state            综合状态
POST /api/hw               {op, params}  硬件操作（root 直控 / agent 代理）
POST /api/script/save      {name, content}
POST /api/script/analyze   {name}         未知脚本跑之前先看风险（自家 #S2PKG 包免扫）
POST /api/script/start     {name}          以 pty 方式启动脚本（支持交互）
GET  /api/script/poll?job= 拉取 pty 增量输出
POST /api/script/write     {job, data}     往脚本 stdin 注入输入
POST /api/script/kill      {job}           强制结束脚本
GET  /api/log?name=        日志尾部
POST /api/restart          {port} 改端口并自重启
"""

import fcntl
import functools
import glob
import gzip
import json
import os
import stat
import pty
import pwd
import re
import secrets
import select
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hwctl  # noqa: E402
import s2gate  # noqa: E402  脚本窗口准入/留痕层（脚本网关-1.0.0）
import s2post  # noqa: E402  升级收尾（升级重启后由新代码执行）

HERE = os.path.dirname(os.path.abspath(__file__))
PUBLIC = os.path.join(HERE, "public")

# 版本化静态资产内容固定，预压缩一次；请求时按 Accept-Encoding 选用。
# 6 个首屏资源合计约 500KB，gzip 后约 163KB（33%），对手机弱网收益最大。
# （apple-design.css 已合并进 linear-design.css，首屏资源从 7 个减为 6 个）
#
# 0.0.7.82 启动提速：旧版在模块导入时同步用 level 9 压全部 7 个文件，A55 上
# 约 125~200ms，全在监听建立之前。现在 level 降到 6（体积仅增约 2%、速度快
# 2~3 倍），且只有 index.html（39KB，约 1ms）同步压缩——它是登录后首屏关键
# 资源，也保证 GZIP_STATIC 立即可用；其余 6 个放后台线程预热，请求未命中时
# 由 _gzip_static_for 现场压缩兜底，任何时刻都能拿到 gzip。
GZIP_STATIC = {}
GZIP_STATIC_LOCK = threading.Lock()
GZIP_LEVEL = 6


def _gzip_static_name(name):
    """压缩单个静态资源并回填 GZIP_STATIC；文件缺失则跳过。"""
    try:
        with open(os.path.join(PUBLIC, name), "rb") as f:
            packed = gzip.compress(f.read(), GZIP_LEVEL)
        with GZIP_STATIC_LOCK:
            GZIP_STATIC[name] = packed
        return packed
    except OSError:
        return None


def _gzip_static_for(name):
    """取预压缩结果；预热未完成时现场压一次并回填，保证 gzip 始终可用。"""
    packed = GZIP_STATIC.get(name)
    if packed is not None:
        return packed
    return _gzip_static_name(name)


def _warm_static_gzip():
    """后台预热其余静态资源，不阻塞监听建立。"""
    for _name in ("app.js", "cards.js", "style.css", "cards.css",
                  "wocyber-compat.css", "linear-design.css"):
        if _name not in GZIP_STATIC:
            _gzip_static_name(_name)


# index.html 同步压缩（约 1ms）：首屏关键，且让 GZIP_STATIC 在模块加载后即可用。
_gzip_static_name("index.html")


@functools.lru_cache(maxsize=2)
def _gzip_login_html(html):
    """登录页压缩结果缓存（桌面页 + 手机页各一份）。

    桌面登录页内联 three.js，约 1MB，level 6 压一次在 x86 上约 40~60ms、
    RK3568 的 A55 上约 150~350ms。/login 是免鉴权入口，每次请求都压一遍
    等于给局域网留了个 CPU 放大面；而页面内容是常量，压一次缓存住即可。
    缓存键是 bytes，CPython 会把 hash 存在对象里，命中时是 O(1)。
    """
    return gzip.compress(html, 6)


_WARM_LOCK = threading.Lock()
_WARM_LAST = None        # 秒；上一次真正起线程预热的 monotonic 时刻，None = 还没预热过


def _warm_login_snapshot():
    """/login 命中时在后台预热首帧快照；同一时刻最多一个线程，且至少间隔 2 秒。

    旧实现在 `_access_login_page()` 里每来一个 /login 就起一个守护线程：
    `hwctl.warm_boot_snapshot()` 内部虽然有 `_BOOT_BUSY` 占位和刷新间隔，
    但**线程本身已经建出来了**，进来只做一次判断就退出。/login 免鉴权、无频控，
    局域网刷它就能刷出成百上千个短命线程，在 A55 上是实打实的调度开销。

    这里把「建线程」这一步也节流掉：锁内先判间隔、命中就直接返回，
    锁外再起线程（持锁起线程会把异常路径也串行化）。间隔取 hwctl 的
    `_BOOT_REFRESH_GAP`，两边不各自维护一份常量，避免日后漂移。
    """
    global _WARM_LAST
    warm = getattr(hwctl, "warm_boot_snapshot", None)
    if not warm:
        return
    gap = getattr(hwctl, "_BOOT_REFRESH_GAP", 2.0)
    try:
        gap = float(gap)
    except (TypeError, ValueError):
        gap = 2.0
    now = time.monotonic()
    with _WARM_LOCK:
        # None 表示还没预热过。不要用 0.0 当哨兵：monotonic 在 Linux 上是开机
        # 以来的秒数，设备刚起来 1 秒内收到 /login 时 now - 0.0 会小于间隔，
        # 首次预热反而被吞掉。
        if _WARM_LAST is not None and now - _WARM_LAST < gap:
            return
        _WARM_LAST = now
    try:
        threading.Thread(target=warm, daemon=True).start()
    except Exception:
        pass


def _first_screen_assets():
    """从 index.html 解析首屏版本化资源（as 类型 + URL）。

    版本号只在 index.html 维护；这里解析而非硬编码，避免升级时两处漂移。
    解析失败时安全返回空列表（登录页退化为不预取，不影响功能）。
    """
    try:
        with open(os.path.join(PUBLIC, "index.html"), encoding="utf-8") as f:
            html = f.read()
    except OSError:
        return []
    out = []
    for m in re.finditer(r'<(link|script)[^>]+(?:href|src)="([^"]+\.(?:css|js)\?v=[^"]+)"', html):
        url = m.group(2)
        out.append(("style" if ".css" in url else "script", url))
    return out


def _first_screen_preloads():
    """桌面登录页直接写在 <head> 里的首屏 preload 标签。"""
    return "".join(
        '<link rel="preload" as="%s" href="%s">' % (as_type, url)
        for as_type, url in FIRST_SCREEN_ASSETS
    )


FIRST_SCREEN_ASSETS = _first_screen_assets()
FIRST_SCREEN_PRELOADS = _first_screen_preloads()
FIRST_SCREEN_PRELOAD_JSON = json.dumps(
    [{"as": as_type, "href": url} for as_type, url in FIRST_SCREEN_ASSETS],
    ensure_ascii=False,
)


DESKTOP_LOGIN_HTML_FILE = os.path.join(HERE, "login_desktop.html")
_LOGIN_PRELOAD_TOKEN = b"<!--S2_FIRST_SCREEN_PRELOADS-->"
try:
    with open(DESKTOP_LOGIN_HTML_FILE, "rb") as _f:
        _DESKTOP_LOGIN_HTML = _f.read()
except OSError:
    _DESKTOP_LOGIN_HTML = b""


def _desktop_login_html():
    """桌面 3D 登录页：独立 HTML 只存一份常量，首屏 preload 按 index.html 版本注入。

    页面内容从 server.py 内联字符串搬到随包 HTML，避免 1MB 模板参与 Python
    源码解析；运行时仍只读一次并常驻内存，请求路径没有任何文件 IO。
    """
    if not _DESKTOP_LOGIN_HTML:
        return ("<!doctype html><meta charset=utf-8><title>S2</title>"
                "<p style='font:14px sans-serif;padding:24px'>"
                "登录页资源缺失，请重新安装应用。</p>").encode("utf-8")
    return _DESKTOP_LOGIN_HTML.replace(
        _LOGIN_PRELOAD_TOKEN, FIRST_SCREEN_PRELOADS.encode("utf-8"))


def _is_mobile_login(headers):
    """按请求头判定手机/触摸设备：手机端只给密码登录页，不下载 3D 查看器。

    Sec-CH-UA-Mobile 是浏览器明确给出的移动信号，优先采用；没有时退回 UA。
    UA 里的 "Mobile" 同时覆盖 Android Chrome 与 iPadOS（UA 带 Mobile/xxx）。
    """
    ch = (headers.get("Sec-CH-UA-Mobile") or "").strip().lower()
    if ch in ("?1", "1", "true"):
        return True
    ua = headers.get("User-Agent") or ""
    return bool(re.search(
        r"Android|iPhone|iPad|iPod|Mobile|Windows Phone|BlackBerry|Opera Mini|IEMobile",
        ua, re.I))


def _mobile_login_html():
    """手机端登录页：只有密码输入框，零 3D / WebGL 代码。

    与桌面 3D 页共用同一套登录契约（POST /api/access/login、X-S2-Request:1、
    成功 location.replace('/')、空值前端提示、登录框配色）。首屏资源不再写在
    <head> 里静态预取（会和登录页本身抢带宽），改为密码框渲染后空闲时动态注入，
    输入口令的几秒里主控制台资源照样能到位。
    """
    return (r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="color-scheme" content="light">
<title>S2 硬件控制台验证</title>''' + r'''
<style>
:root { color-scheme:light; font:14px "Segoe UI","Microsoft YaHei UI","PingFang SC",system-ui,sans-serif; }
*,*::before,*::after { box-sizing:border-box; }
html { height:100%; }
/* 旧 WebView 不认 svh 时会丢掉 min-height，body 塌成内容高度，卡片被顶到浏览器工具栏下面。
   三层兜底：100% → 100vh → 100svh；JS 还会用 visualViewport 再校正一次。 */
body { margin:0; min-height:100%; background:#E8EDF2; color:#1f2733; display:grid; place-items:center;
  padding:calc(20px + env(safe-area-inset-top,0px)) 16px calc(20px + env(safe-area-inset-bottom,0px));
  min-height:100vh; min-height:100svh; }
.login-box { position:relative; width:min(360px,100%); padding:28px; border:1px solid rgba(31,39,51,.10);
  border-radius:16px; background:#fff; box-shadow:0 18px 50px rgba(14,23,37,.10); color:#1f2733;
  transition:opacity .16s ease-out,transform .16s ease-out; }
/* 登录成功后先淡出卡片再跳首页：避免「正在验证…」直接切成白屏的生硬感 */
body.leaving .login-box { opacity:0; transform:scale(.985); }
.login-box h2 { margin:0; font-size:22px; line-height:1.25; color:#16202c; letter-spacing:.2px; }
.pwd { position:relative; margin-top:18px; }
.login-box input { width:100%; min-height:48px; padding:12px 62px 12px 13px; margin-top:0;
  border:1px solid #d5dde7; border-radius:9px; background:#f4f7fb; color:#1f2733; font:inherit; font-size:15px;
  transition:border-color .18s,box-shadow .18s,background .18s; }
.login-box input::placeholder { color:#8b96a5; }
.login-box input:focus { border-color:#4b8cff; background:#fff; box-shadow:0 0 0 3px rgba(75,140,255,.14); outline:0; }
/* 手机浏览器对密码框强制自动填充时会盖一层深色/黄色底，浅色主题下必须压回输入框本色 */
.login-box input:-webkit-autofill,
.login-box input:-webkit-autofill:focus {
  -webkit-text-fill-color:#1f2733;
  -webkit-box-shadow:0 0 0 1000px #f4f7fb inset;
  box-shadow:0 0 0 1000px #f4f7fb inset;
  caret-color:#1f2733;
}
.eye { position:absolute; top:50%; right:6px; transform:translateY(-50%); min-width:48px; height:34px;
  border:0; border-radius:7px; background:transparent; color:#6b7686; font-size:12px; font-weight:500; cursor:pointer; }
.eye:hover,.eye:focus-visible { color:#16202c; background:rgba(31,39,51,.06); outline:0; }
/* 按钮是唯一提交入口（输入不再自动登录）：描边样式，和填充灰的输入框区分开 */
.login-box button[type=submit] { width:100%; min-height:44px; padding:11px; margin-top:14px;
  display:flex; align-items:center; justify-content:center; gap:8px;
  border:1px solid #cfd9e4; border-radius:9px; background:#fff; color:#3a4453;
  font-weight:600; font-size:14px;
  transition:background .15s,border-color .15s,transform .12s,opacity .12s; }
.login-box button[type=submit]:hover:not(:disabled) { background:#f1f5fa; border-color:#b9c6d6; }
.login-box button[type=submit]:active:not(:disabled) { transform:translateY(1px); }
.login-box button[type=submit]:disabled { opacity:.6; cursor:default; }
/* 提交中转圈：浅底上用深灰描边 */
.login-box button[type=submit][aria-busy="true"]::before {
  content:""; flex:none; width:13px; height:13px; border-radius:50%;
  border:2px solid rgba(58,68,83,.26); border-top-color:#3a4453;
  animation:s2spin .7s linear infinite;
}
@keyframes s2spin { to { transform:rotate(360deg); } }
.login-box #err { color:#d6455a; min-height:1.4em; margin:8px 0 0; font-size:13px; line-height:1.4; }
/* 没有错误时不占位，避免按钮和提示之间空出一条 */
.login-box #err:empty { display:none; }
.login-box #err.shake { animation:s2shake .28s ease-in-out; }
@keyframes s2shake { 0%,100%{transform:translateX(0)} 25%{transform:translateX(-4px)} 75%{transform:translateX(4px)} }
/* 提示行默认不显示，只在有实际意义时出现（大写锁定） */
.login-box #hint { margin:8px 0 0; font-size:12px; line-height:1.4;
  color:#8b96a5; text-align:left; transition:color .2s; }
.login-box #hint:empty { display:none; }
.login-box #hint.warn { color:#a8701a; }
@media (max-width:720px) { .login-box { padding:22px; } }
@media (prefers-reduced-motion:reduce) {
  .login-box,.login-box input,.login-box button[type=submit] { transition:none; }
  body.leaving .login-box { opacity:1; transform:none; }
  .login-box button[type=submit][aria-busy="true"]::before { animation-duration:1.6s; }
  .login-box #err.shake { animation:none; }
}
</style>
</head>
<body>
  <main class="login-box" role="main" aria-labelledby="login-title">
    <h2 id="login-title">S2 硬件控制台</h2>
    <form id="f">
      <div class="pwd">
        <input id="t" type="password" autocomplete="current-password" placeholder="请输入密码" autofocus maxlength="128" enterkeyhint="go" aria-label="访问口令">
        <button id="eye" class="eye" type="button" aria-label="显示密码" aria-pressed="false">显示</button>
      </div>
      <button id="login-btn" type="submit">进入控制台</button>
      <div id="err" role="alert"></div>
      <div id="hint"></div>
    </form>
  </main>
<script>
(function () {
  var f = document.getElementById('f'), t = document.getElementById('t'),
      err = document.getElementById('err'), btn = document.getElementById('login-btn'),
      eye = document.getElementById('eye'), body = document.body;

  /* 真机浏览器工具栏会吃掉一截高度，且部分 WebView 不认 svh。
     CSS 已有 100% → 100vh → 100svh 三层兜底，这里再用 visualViewport
     把 body 高度校正到真正可见区域，保证卡片始终在可见区垂直居中。 */
  function fitViewport() {
    var vv = window.visualViewport;
    var h = (vv && vv.height) || window.innerHeight || document.documentElement.clientHeight;
    if (h) body.style.minHeight = Math.round(h) + 'px';
  }
  fitViewport();
  window.addEventListener('resize', fitViewport, {passive:true});
  window.addEventListener('orientationchange', fitViewport, {passive:true});
  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', fitViewport, {passive:true});
    window.visualViewport.addEventListener('scroll', fitViewport, {passive:true});
  }

  function setPwdVisible(on) {
    t.type = on ? 'text' : 'password';
    eye.textContent = on ? '隐藏' : '显示';
    eye.setAttribute('aria-pressed', on ? 'true' : 'false');
    eye.setAttribute('aria-label', on ? '隐藏密码' : '显示密码');
  }
  eye.addEventListener('click', function () {
    setPwdVisible(t.type === 'password');
    t.focus();
  });

  /* ---- 仅手动提交 ----
     输入密码不再自动提交：必须点「进入控制台」或按回车确认，避免打字过程中
     误触发登录、消耗服务端失败配额。 */
  var busy = false, navigated = false;

  var hint = document.getElementById('hint');
  function setHint(text, warn) {
    if (!hint) return;
    hint.textContent = text;
    hint.className = warn ? 'warn' : '';
  }

  function shake() {
    err.classList.remove('shake');
    void err.offsetWidth;          /* 强制重排，让动画能重复触发 */
    err.classList.add('shake');
  }

  /* 大写锁定是密码输错的常见原因，直接提示比让用户盲试划算 */
  function capsCheck(e) {
    var on = false;
    try { on = e.getModifierState && e.getModifierState('CapsLock'); } catch (_) {}
    setHint(on ? '大写锁定已开启' : '', on);
  }
  t.addEventListener('keydown', capsCheck);
  t.addEventListener('keyup', capsCheck);

  t.addEventListener('input', function () {
    if (err.textContent) err.textContent = '';
  });

  async function submit() {
    if (busy) return;
    var v = t.value;
    if (!v) {
      err.textContent = '请输入密码'; shake(); t.focus();
      return;
    }
    busy = true;
    err.textContent = '';
    btn.disabled = true;
    btn.setAttribute('aria-busy', 'true');
    btn.textContent = '正在验证…';
    try {
      var r = await fetch('/api/access/login', {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-S2-Request': '1'},
        credentials: 'same-origin',
        body: JSON.stringify({token: v})
      });
      var d = await r.json();
      if (d.ok) {
        /* 已拿到 Set-Cookie。先让卡片淡出再跳首页，避免按钮文字在跳转前
           被 finally 改回「进入控制台」闪一下，也避免旧页直接切成白屏。
           reduced-motion 用户不等待动画。 */
        navigated = true;
        body.classList.add('leaving');
        var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        setTimeout(function () { location.replace('/'); }, reduce ? 0 : 150);
        return;
      }
      err.textContent = d.msg || '验证失败';
      shake();
      if (r.status !== 429) { t.value = ''; t.focus(); t.select(); }
    } catch (_) {
      err.textContent = '连接失败，请重试';
      shake();
    } finally {
      busy = false;
      /* 成功路径上按钮不该再闪回原样——卡片正在淡出，等首页接管即可 */
      if (!navigated) {
        btn.disabled = false;
        btn.removeAttribute('aria-busy');
        btn.textContent = '进入控制台';
      }
    }
  }

  f.onsubmit = function (e) {
    e.preventDefault();
    submit();
  };

  t.focus();
  setHint('', false);

  /* 首屏资源预取挪到密码框渲染完成之后：先让用户看到输入框，等页面空闲再
     下载控制台 CSS/JS，避免和登录页抢带宽。登录成功后这些资源已进缓存。 */
  (function warmFirstScreen() {
    var assets = ''' + FIRST_SCREEN_PRELOAD_JSON + r''';
    if (!assets || !assets.length) return;
    function warm() {
      assets.forEach(function (a) {
        var l = document.createElement('link');
        l.rel = 'preload';
        l.as = a.as;
        l.href = a.href;
        document.head.appendChild(l);
      });
    }
    if (window.requestIdleCallback) requestIdleCallback(warm, {timeout: 1200});
    else setTimeout(warm, 260);
  })();
})();
</script>
</body>
</html>
''').encode("utf-8")


DEFAULT_PORT = 18899      # manifest 的 service_port，也是未配置 PORT 时的默认值
PORT = int(os.environ.get("PORT", str(DEFAULT_PORT)))
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "").strip()
AGENT = os.environ.get("S2_AGENT_URL", "http://127.0.0.1:8899")
AGENT_TOKEN_FILE = os.environ.get(
    "S2_AGENT_TOKEN_FILE", "/run/s2hwctl/agent.token")
VAR_DIR = os.environ.get("S2_VAR_DIR", "/var/apps/wocyber_S2/var")
ETC_DIR = os.environ.get("S2_ETC_DIR", "/var/apps/wocyber_S2/etc")
SETTINGS_FILE = os.path.join(ETC_DIR, "settings.conf")
# 控制台操作统一使用网页访问会话授权。
SCRIPTS_DIR = os.path.join(VAR_DIR, "scripts")

# 内置脚本白名单：只有这几个是"随应用发的一键脚本"，不可删、显示为内置。
# 判定"是否内置"只能看名单，不能看目录 —— 因为上传落点一旦回退到 SCRIPTS_DIR，
# 目录判定会把所有外来脚本误判成内置，结果就是"能上传、删不掉"。
# 单一真源：名单只在 hwctl 里维护一份。这里原本抄了一份，
# 结果加了 20-开关机声光特效.sh 只改了 hwctl，server.py 这份还是旧的三项：
# 脚本列表显示"内置"，执行 / 网关 / 删除三处却按外来脚本处理，照样弹危险确认。
BUILTIN_SCRIPT_NAMES = hwctl.BUILTIN_SCRIPT_NAMES
# 随包固化名单（含自愈包与 SATA/USB 模块安装包）：不可删除。mock hwctl 的测试
# 没有这两个属性，统一用 getattr 兜底，保持老测试不受影响。
PINNED_SCRIPT_NAMES = getattr(hwctl, "PINNED_SCRIPT_NAMES", ())

# 用户脚本落点：直接复用 hwctl 的解析结果，不在这一层另写一份 ——
# 两处各写一份是上一版的坑：server.py 算对了、hwctl.list_scripts() 还是空，
# 于是文件被搬去外置区、列表里却一个都不显示。
SHARE_SCRIPTS = hwctl.share_scripts_dir()


def script_target_dir():
    return SHARE_SCRIPTS if SHARE_SCRIPTS else SCRIPTS_DIR


def _is_builtin_script(path):
    return os.path.basename(path) in BUILTIN_SCRIPT_NAMES


def _is_pinned_script(name_or_path):
    """随包固化脚本：内置白名单 + 随包 .run（自愈包/模块）。不可删除。"""
    nm = os.path.basename(str(name_or_path or ""))
    if not nm:
        return False
    if nm in PINNED_SCRIPT_NAMES:
        return True
    fn = getattr(hwctl, "_is_pinned_name", None)
    return bool(fn(nm)) if callable(fn) else False



_S2PKG_VER_RE = re.compile(r"#S2PKG:.*ver=([0-9][0-9A-Za-z.]*)")


def s2pkg_ver(path):
    """读模块包声明头里的版本（前 5 行那行 #S2PKG:... ver=x.y.z）。

    与 cmd/install_callback 里的 s2mod_ver() 同口径：取不到返回空字符串。
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            head = "".join(f.readline() for _ in range(5))
    except OSError:
        return ""
    m = _S2PKG_VER_RE.search(head)
    return m.group(1) if m else ""


def s2ver_cmp(a, b):
    """按点分段逐段比数字，返回 -1/0/1；读不到版本号的一概当最旧。"""
    pa = [x for x in (a or "").split(".") if x]
    pb = [x for x in (b or "").split(".") if x]
    for i in range(max(len(pa), len(pb))):
        xa = pa[i] if i < len(pa) and pa[i].isdigit() else "0"
        xb = pb[i] if i < len(pb) and pb[i].isdigit() else "0"
        ia, ib = int(xa), int(xb)
        if ia > ib:
            return 1
        if ia < ib:
            return -1
    return 0


def _move_file(src, dst):
    try:
        os.replace(src, dst)
        return True
    except Exception:
        try:
            shutil.copy2(src, dst)
            os.remove(src)
            return True
        except Exception:
            return False


def s2pkg_ver_bytes(raw):
    """从上传的原始字节里取声明头版本（还没落盘就要判版本，只能读内存）。"""
    try:
        head = raw[:4096].decode("utf-8", "replace")
    except Exception:
        return ""
    m = _S2PKG_VER_RE.search("\n".join(head.splitlines()[:5]))
    return m.group(1) if m else ""


def _mod_existing(name):
    """同名模块现在处在哪一态、版本多少。三态互斥，取版本最高的那份作对照。

    返回 {"where": 已装/清单/待安装, "ver": "x.y.z"} 或 None。
    """
    cands = ((hwctl.MOD_INSTALLED, "已装"),
             (hwctl.MOD_PENDING, "待安装"),
             (SHARE_SCRIPTS, "清单"),
             (SCRIPTS_DIR, "清单"))
    best = None
    for d, label in cands:
        if not d:
            continue
        p = os.path.join(d, name)
        if not os.path.exists(p):
            continue
        v = s2pkg_ver(p)
        if best is None or s2ver_cmp(v, best["ver"]) > 0:
            best = {"where": label, "ver": v, "path": p}
    return best


def _migrate_ext_scripts():
    """把误落在内置区的外来脚本搬回外置目录。幂等，失败不阻断启动。"""
    if not SHARE_SCRIPTS or os.path.abspath(SHARE_SCRIPTS) == os.path.abspath(SCRIPTS_DIR):
        return 0
    moved = 0
    # 目录不存在时由我们自己建：属主必须给降权用户，否则全局 700 + root 属主
    # 会让 wocyber_S2 连目录都进不去，脚本执行直接 Permission denied(126)。
    # 已存在（fnOS 建的 wocyber_S2:wocyber_S2 700）就一律不动它 —— 那是它的 ACL 领地。
    need_own = not os.path.isdir(SHARE_SCRIPTS)
    try:
        os.makedirs(SHARE_SCRIPTS, mode=0o755, exist_ok=True)
    except Exception:
        return 0
    # 目录可能由安装器（root）先建好，也可能本就是 fnOS 给的 wocyber_S2 700。
    # 判据只看属主：不是降权用户就移交 + 给 750；已经是它就原样不动，
    # 免得把 fnOS 的 ACL 领地改成全局可读。
    try:
        _ids = s2gate.drop_ids()
        if _ids and (need_own or os.stat(SHARE_SCRIPTS).st_uid != _ids[0]):
            os.chown(SHARE_SCRIPTS, _ids[0], _ids[1])
            os.chmod(SHARE_SCRIPTS, 0o750)
    except Exception:
        pass
    for pat in ("*.sh", "*.run"):
        for f in glob.glob(os.path.join(SCRIPTS_DIR, pat)):
            if _is_builtin_script(f):
                continue
            dst = os.path.join(SHARE_SCRIPTS, os.path.basename(f))
            # 同名已在共享区：先比声明头版本，绝不盲目覆盖 —— os.replace 本身会盖掉
            # 同名，那就是"拿私有区残留的老模块顶掉共享区的新版本"。
            if os.path.isfile(dst) and s2ver_cmp(s2pkg_ver(f), s2pkg_ver(dst)) <= 0:
                # 不比共享区新（同版 / 更旧 / 两边都读不到版本）：把这份残留收进回收站。
                # 留着不管更糟 —— list_scripts 先扫 SCRIPTS_DIR，会让旧版本在清单里
                # 顶替共享区那个新版本，变成"看得见却永远升不上去"。
                # 0.0.7.42：不再直接删；用户仍能找回这份被去重的文件。
                ok, _msg = hwctl.trash_script(f)
                if ok:
                    moved += 1
                continue
            if _move_file(f, dst):
                moved += 1
    return moved


try:
    _moved = _migrate_ext_scripts()
except Exception:
    _moved = 0


# ---------------- 外来卡片（由 .run 安装的卡片模块） ----------------
# 卡片只做"呈现 + 把策略递到执行层"，不碰硬件；执行层文件由驱动包负责。
CARDS_DIR = os.environ.get("S2_CARDS_DIR", "/usr/local/share/s2-cards")
CARDS_STATE = os.environ.get("S2_CARDS_STATE", "/var/lib/s2-cards/active.json")
CARD_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,40}$")
CARD_FILE_OK = (".js", ".css", ".html", ".png", ".svg", ".json")

# 卡片待安装区：单一真源在 hwctl（脚本清单要和这里读同一份目录）。
# 「移除这张卡」把卡片目录整体搬过去，卡片位真空出来；清单里随即多出一条
# 「待安装」条目，点一下就原样装回来。搬不动时退回"只记账隐藏"，不假装成功。
CARDS_PENDING = hwctl.CARDS_PENDING

# 内置卡片登记表：只登记"子类归属"，用于同子类出现多张卡时装配容器。
# span >= 6 的大卡走标签切换，span < 6 的小卡走下拉选择（也可由 card.json 显式声明）。
# 风扇不再登记内置位：该子类完全由卡片模块构成（随包带一张 fan-curve，也可另装同类卡；
# 用户把卡片全删完时 /api/cards 里就没有 fan 组了，前端据此整块隐藏，风扇转由
# s2hw-daemon 按 /etc/s2hwctl/fan.conf 继续跑）。
BUILTIN_CARDS = [
    {"id": "power-led-builtin", "title": "电源灯", "subclass": "power-led", "span": 4, "builtin": True},
    {"id": "disk-led-builtin", "title": "硬盘灯", "subclass": "disk-led", "span": 4, "builtin": True},
    {"id": "beeper-builtin", "title": "蜂鸣器", "subclass": "beeper", "span": 4, "builtin": True},
    {"id": "schedule-builtin", "title": "定时开关机", "subclass": "schedule", "span": 4, "builtin": True},
]


def _pres_of(span, decl):
    """呈现形态：显式声明优先；否则大卡标签、小卡下拉。"""
    if decl in ("tabs", "select"):
        return decl
    try:
        return "tabs" if int(span) >= 6 else "select"
    except (TypeError, ValueError):
        return "tabs"


def _cards_scan():
    """扫描 CARDS_DIR/<id>/card.json。坏文件直接跳过，不抛错（一张坏卡不能拖垮整页）。"""
    out = []
    try:
        names = sorted(os.listdir(CARDS_DIR))
    except OSError:
        return out
    for name in names:
        if not CARD_ID_RE.match(name):
            continue
        p = os.path.join(CARDS_DIR, name, "card.json")
        if not os.path.isfile(p):
            continue
        try:
            with open(p, "r", encoding="utf-8") as f:
                m = json.load(f)
        except Exception:  # noqa
            continue
        if not isinstance(m, dict):
            continue
        sub = str(m.get("subclass", "")).strip()
        if not sub:
            continue
        try:
            span = int(m.get("span", 4) or 4)
        except (TypeError, ValueError):
            span = 4
        out.append({
            "id": name,
            "title": str(m.get("title", name)),
            "subclass": sub,
            "span": span,
            "presentation": _pres_of(span, m.get("presentation")),
            "version": str(m.get("version", "")),
            "ops": list(m.get("ops") or []),
            "builtin": False,
        })
    return out


def _cards_state_read():
    try:
        with open(CARDS_STATE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            return {}
    except Exception:  # noqa
        return {}
    # 0.0.4.3：老状态里默认激活的 fan-curve 扩展卡已并入内置风扇卡，
    # 继续装配只会多出隐藏的标签栏与重复卡片。读取时一次性迁移到待安装区，
    # 卡文件不删，用户需要时仍可从待安装区装回。
    off = set(_cards_disabled(d))
    cur, lk = _sub_state(d, "fan")
    if "fan-curve" not in off and (cur == "fan-curve" or lk == "fan-curve"):
        off.add("fan-curve")
        _cards_disabled_set(d, sorted(off))
        d["fan"] = {"active": "", "locked": ""}
        try:
            _cards_state_write(d)
        except Exception:  # noqa
            pass
    return d


def _cards_state_write(d):
    with hwctl._file_lock(CARDS_STATE):
        hwctl._atomic_write(CARDS_STATE, json.dumps(d, ensure_ascii=False, indent=2))


READONLY_OPS = ("status", "list", "read", "get", "info")


def _sub_state(act, sub):
    """返回 (active_id, locked_id)。兼容旧的扁平格式 {sub: id} 与新的 {sub: {active, locked}}。"""
    v = act.get(sub)
    if isinstance(v, dict):
        return str(v.get("active") or ""), str(v.get("locked") or "")
    if isinstance(v, str):
        return v, ""
    return "", ""


def _sub_state_set(act, sub, active=None, locked=None):
    cur_id, cur_lk = _sub_state(act, sub)
    nid = cur_id if active is None else active
    nlk = cur_lk if locked is None else locked
    act[sub] = {"active": nid, "locked": nlk}
    return nid, nlk


def _cards_disabled(act):
    v = act.get("__disabled__")
    return [str(x) for x in v] if isinstance(v, list) else []


def _cards_disabled_set(act, ids):
    act["__disabled__"] = sorted(set(str(x) for x in ids))


# ---- 卡片位 ↔ 待安装区 ------------------------------------------------------
def _card_dir(cid):
    return os.path.join(CARDS_DIR, cid)


def _card_move_to_pending(cid):
    """把已装卡片整体搬到待安装区。返回 (ok, 说明文案)，失败不抛错。

    搬走而不是删掉：卡片只是"从卡片位退下"，本体留着，随时能从清单装回来。
    """
    src = _card_dir(cid)
    dst = os.path.join(CARDS_PENDING, cid)
    if not os.path.isdir(src):
        return False, "卡片目录已不在磁盘上（此前可能已被搬走）"
    try:
        os.makedirs(CARDS_PENDING, exist_ok=True)
        if os.path.isdir(dst):                       # 旧待安装副本一律作废，避免叠壳
            shutil.rmtree(dst, ignore_errors=True)
        shutil.move(src, dst)
        return True, "已移到待安装区，脚本窗口的清单里会多出一条「待安装」，点它即可装回来"
    except Exception as e:  # noqa
        return False, "移到待安装区失败（%s）；卡片文件仍留在卡片位，只是界面上被隐藏" % e


def _card_install_from_pending(cid):
    """把待安装区里的卡片装回卡片位并切到它。返回 (ok, 文案)。"""
    if not CARD_ID_RE.match(cid or ""):
        return False, "卡片 id 不合法"
    src = os.path.join(CARDS_PENDING, cid)
    dst = _card_dir(cid)
    if not os.path.isfile(os.path.join(src, "card.json")):
        return False, "待安装区里没有这张卡"
    if os.path.isdir(dst):
        return False, "这张卡已经在卡片位上了"
    meta = {}
    try:
        with open(os.path.join(src, "card.json"), "r", encoding="utf-8") as f:
            meta = json.load(f) or {}
    except Exception:  # noqa
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    try:
        os.makedirs(CARDS_DIR, exist_ok=True)
        shutil.move(src, dst)
    except Exception as e:  # noqa
        return False, "安装失败：%s" % e
    st = _cards_state_read()
    _cards_disabled_set(st, [x for x in _cards_disabled(st) if x != cid])
    sub = str(meta.get("subclass") or "").strip()
    if sub:
        _sub_state_set(st, sub, active=cid, locked="")
    _cards_state_write(st)
    return True, "已安装「%s」并切换到它" % str(meta.get("title") or cid)


def cards_payload():
    """所有子类的成员清单 + 当前生效卡片 + 锁定状态。

    前端只要该子类出现外来卡就装配容器（单卡也出标签条）。
    BUILTIN_CARDS 只登记"确有内置控件的子类"；风扇这类纯卡片子类不登记，
    卡片全被移除时这里就没有该子类的组，前端据此把整块卡片位隐藏。
    """
    act = _cards_state_read()
    off = set(_cards_disabled(act))
    groups = {}
    for c in BUILTIN_CARDS:
        groups.setdefault(c["subclass"], []).append(
            dict(c, presentation=_pres_of(c["span"], None), ops=[]))
    for c in _cards_scan():
        if c["id"] in off:
            continue
        groups.setdefault(c["subclass"], []).append(c)
    out = []
    for sub, members in groups.items():
        pres = "tabs" if any(m["presentation"] == "tabs" for m in members) else "select"
        ids = [m["id"] for m in members]
        ext = [m["id"] for m in members if not m.get("builtin")]
        cur, lock = _sub_state(act, sub)
        if cur in ids and (cur in ext or not ext):
            active = cur
        else:
            # 有外来卡时内置位只当挂载锚点，不占「生效」名额：哪怕旧状态里存的是 builtin，
            # 也落到外来卡上，否则 cards_guard 会把这张卡自己的写操作判成待机
            active = ext[0] if ext else ids[0]
        out.append({"subclass": sub, "presentation": pres, "active": active,
                    "locked": lock if lock in ids else "",
                    "members": members, "disabled": sorted(off)})
    return {"ok": True, "data": {"dir": CARDS_DIR, "groups": out}}


# ---- 风扇子类的兜底：卡片全移除后回到应用自带默认曲线 --------------------------
# 卡片全部移除时交还系统原生温控（与 hwctl.NATIVE_FAN 口径一致），不再留自定义曲线。
# 后面的温度/占空比锚点仅作字段占位，native 模式下 daemon 不读取。
FAN_PARAMS_CONF = os.environ.get("S2_FAN_CONF", "/etc/s2hwctl/fan.conf")
FAN_PARAMS_DEFAULTS = [
    ("POLICY", "native"), ("MODE", "native"), ("TEMP_PROFILE", "native"), ("FAN_UI_MODE", "native"),
    ("HDD_T1", "42"), ("HDD_T2", "48"), ("HDD_T3", "52"), ("HDD_T4", "55"),
    ("HDD_D2", "30"), ("HDD_D3", "70"),
    ("CPU_T1", "60"), ("CPU_T2", "65"), ("CPU_T3", "72"), ("CPU_T4", "80"),
    ("CPU_D2", "30"), ("CPU_D3", "70"),
]


def _fan_restore_defaults():
    """把 fan.conf 复位成系统原生温控（与 hwctl.NATIVE_FAN 一致），白名单外的键原样保留。返回是否真的写了盘。"""
    if not os.path.isdir(os.path.dirname(FAN_PARAMS_CONF)):
        return False                        # 控制台自己的配置目录还没建，不动任何文件
    keys = set(k for k, _ in FAN_PARAMS_DEFAULTS)
    keep = []
    try:
        with open(FAN_PARAMS_CONF, "r", encoding="utf-8") as f:
            for line in f:
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                if s.split("=", 1)[0].strip() in keys:
                    continue
                keep.append(s)
    except OSError:
        keep = []
    body = ["# 控制台卡片框架复位：风扇卡片已全部移除，交还系统原生温控"]
    body += ["%s=%s" % (k, v) for k, v in FAN_PARAMS_DEFAULTS]
    body += keep
    try:
        with hwctl._file_lock(FAN_PARAMS_CONF):
            hwctl._atomic_write(FAN_PARAMS_CONF, "\n".join(body) + "\n")
    except OSError:
        return False
    return True


def _after_card_removed(subclass):
    """卡片被移除后的收尾。风扇子类一张不剩就复位策略参数，返回要拼进提示的短句。"""
    if subclass != "fan":
        return ""
    for g in cards_payload()["data"]["groups"]:
        if g["subclass"] == "fan":
            return ""                       # 还有别的风扇卡在，交给它继续管
    if _fan_restore_defaults():
        return "；风扇卡片已全部移除，已交还系统原生温控"
    return ""


def cards_find(cid):
    """(group, member) 或 None"""
    for g in cards_payload()["data"]["groups"]:
        for m in g["members"]:
            if m["id"] == cid:
                return g, m
    return None


def cards_guard(cid, op):
    """互锁：同一子类里只有当前生效的卡片允许写操作，待机卡只读。
    返回 (ok, msg)。"""
    hit = cards_find(cid)
    if not hit:
        return False, "卡片不存在：%s" % cid
    g, m = hit
    if m.get("builtin") or op in READONLY_OPS:
        return True, ""
    if g["active"] != cid:
        name = g["active"]
        for x in g["members"]:
            if x["id"] == name:
                name = x.get("title") or name
                break
        return False, "「%s」当前处于待机（生效的是「%s」）。互锁：同一子类同时只有一张卡能写，先切到它再操作。" % (
            m.get("title") or cid, name)
    return True, ""



def card_dir(cid):
    if not CARD_ID_RE.match(cid or ""):
        return None
    d = os.path.join(CARDS_DIR, cid)
    return d if os.path.isdir(d) else None


def card_run(cid, op, params, timeout=20):
    """执行卡片自带的 run.sh —— 卡片唯一的写面，argv: op + JSON。"""
    okg, msgg = cards_guard(cid, op)
    if not okg:
        return {"ok": False, "code": "standby", "msg": msgg}
    d = card_dir(cid)
    if not d:
        return {"ok": False, "msg": "卡片不存在：%s" % cid}
    try:
        with open(os.path.join(d, "card.json"), "r", encoding="utf-8") as f:
            ops = list(json.load(f).get("ops") or [])
    except Exception:  # noqa
        return {"ok": False, "msg": "card.json 读取失败"}
    if op not in ops:
        return {"ok": False, "msg": "不支持的 op：%s" % op}
    sh = os.path.join(d, "run.sh")
    if not os.path.isfile(sh):
        return {"ok": False, "msg": "卡片缺少 run.sh"}
    try:
        r = subprocess.run(["/bin/bash", sh, str(op), json.dumps(params or {}, ensure_ascii=False)],
                           cwd=d, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return {"ok": False, "msg": "执行超时"}
    out = (r.stdout or b"").decode("utf-8", errors="replace").strip()
    if r.returncode != 0 and not out:
        return {"ok": False, "msg": (r.stderr or b"").decode("utf-8", errors="replace").strip()[:400] or "执行失败"}
    try:
        return json.loads(out.splitlines()[-1])
    except Exception:  # noqa
        return {"ok": r.returncode == 0, "msg": out[:400]}

JOBS = {}
JOB_LOCK = threading.Lock()
JOB_TTL = 3600.0     # 秒；已结束的任务保留 1 小时，够前端取走最后一段输出
JOB_MAX = 200        # 条；超过上限先淘汰最旧的已结束任务
AGENT_OK = None


# ---------------- pid ----------------
def write_pid():
    p = os.environ.get("S2_PID_FILE")
    if p:
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(str(os.getpid()))
        except Exception:
            pass


# ---------------- 硬件操作分发 ----------------
def _agent_token():
    try:
        with open(AGENT_TOKEN_FILE, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def agent_call(op, params):
    token = _agent_token()
    if not token:
        return {"ok": False,
                "msg": "硬件代理鉴权令牌不可用（请确认 s2hw-agent 已启动并生成 %s）"
                       % AGENT_TOKEN_FILE}
    try:
        req = urllib.request.Request(
            AGENT + "/hw",
            data=json.dumps({"op": op, "params": params}).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "X-S2-Agent-Token": token}, timeout=15)
        with urllib.request.urlopen(req) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception as e:  # noqa
        return {"ok": False, "msg": "硬件代理不可用：%s" % e}


def hw_call(op, params):
    global AGENT_OK
    # 登录页阶段预热的首帧快照：只给紧随登录后的第一拍 /api/sensor 与
    # /api/state 用一次，命中即清空。数据仍从这里经鉴权接口下发，登录前拿不到。
    if op in ("sensor", "status"):
        take = getattr(hwctl, "take_boot_snapshot", None)
        warm = take(op) if take else None
        if warm is not None:
            return {"ok": True, "msg": "boot-cache", "data": warm}
    if hwctl.is_root():
        ok, data = hwctl.dispatch(op, params)
        return {"ok": ok, "msg": data if isinstance(data, str) else "",
                "data": data if not isinstance(data, str) else None}
    if AGENT_OK is None:
        try:
            with urllib.request.urlopen(AGENT + "/ping", timeout=2) as r:
                AGENT_OK = (r.status == 200)
        except Exception:
            AGENT_OK = False
    if AGENT_OK:
        return agent_call(op, params)
    # 0.0.2.9 非 root 且无 agent 的只读兜底：采集函数内任一文件竞态/格式异常
    # 不能让整个接口 500；失败时返回结构化错误，前端可读到 msg 而非空白。
    if op in ("status", "sensor"):
        try:
            data = hwctl.collect_status() if op == "status" else hwctl.collect_sensor()
            return {"ok": True, "msg": "readonly", "data": data}
        except Exception as e:  # noqa
            return {"ok": False, "msg": "状态采集失败：%s" % e}
    return {"ok": False, "msg": "当前为应用用户且未部署硬件代理，无法写入硬件；"
                               "请以 root 部署 s2hw-agent，或在应用中心改用 root 安装。"}


# ---------------- 脚本任务（pty 交互会话） ----------------
# 用 pty.fork() 跑脚本而不是管道采集，这样脚本里的 read / select / y-n
# 都能通过网页输入框实时应答；同时也能拿到真正的退出码和 ANSI 颜色。
def _sudo_requires_drop(sudo):
    """s2gate 的 sudo=0 表示脚本声明 root=0，必须降权执行。"""
    try:
        return int(sudo) == 0
    except (TypeError, ValueError):
        return False


def _prepare_script_child(cwd, sudo, drop=None):
    """在 pty 子进程 execv 前设置环境并按网关判定降权；失败由调用方 fail closed。

    drop = (uid, gid, home, name) 是调用方**在 fork 之前**解析好的身份。
    子进程里只做 setgroups/setgid/setuid 这类 syscall：在这里读 /etc/passwd
    需要 malloc，多线程进程 fork 后可能撞上被复制过来的 glibc 锁而永久挂住
    （Python 3.12+ 也会对此打 DeprecationWarning）。
    """
    os.environ["TERM"] = "xterm-256color"
    os.environ.setdefault(
        "PATH", "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin")
    if _sudo_requires_drop(sudo) and hasattr(os, "geteuid") and os.geteuid() == 0:
        if drop is None:
            # 兜底路径（直接调用本函数的老调用方）：解析仍在子进程里做，只此一处
            pw = pwd.getpwnam(s2gate.GATE_USER)
            drop = (pw.pw_uid, pw.pw_gid, pw.pw_dir, pw.pw_name)
        uid, gid, home, name = drop
        if uid == 0 or gid == 0:
            raise RuntimeError("脚本降权用户 %s 不能是 root" % s2gate.GATE_USER)
        os.environ["HOME"] = home
        os.environ["LOGNAME"] = name
        os.environ["USER"] = name
        setgroups = getattr(os, "setgroups", None)
        if setgroups:
            setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    else:
        os.environ.setdefault("HOME", os.path.expanduser("~"))
    os.chdir(cwd or "/")


def _resolve_drop(sudo):
    """fork 之前把降权身份解析好；返回 (uid, gid, home, name) 或 None。

    只做「读 passwd + 校验」，不改变当前进程身份 —— 真正的 setuid 在子进程里做。
    """
    if not (_sudo_requires_drop(sudo) and hasattr(os, "geteuid") and os.geteuid() == 0):
        return None
    pw = pwd.getpwnam(s2gate.GATE_USER)
    if pw.pw_uid == 0 or pw.pw_gid == 0:
        raise RuntimeError("脚本降权用户 %s 不能是 root" % s2gate.GATE_USER)
    return (pw.pw_uid, pw.pw_gid, pw.pw_dir, pw.pw_name)


def _kill_group(pid):
    """杀掉整个进程组。

    pty.fork 的子进程是 session leader（pgid == pid），脚本再起的孙进程
    （smartctl / dd / 安装器）只有 killpg 才收得到；只 kill(pid) 会把它们
    留成 root 孤儿继续跑。
    """
    try:
        os.killpg(os.getpgid(pid), signal.SIGKILL)
        return
    except Exception:      # noqa
        pass
    try:
        os.kill(pid, signal.SIGKILL)
    except Exception:      # noqa
        pass


def _make_waiter(fd):
    """返回 wait(timeout) -> bool：等 fd 可读。

    Linux 的 select() 受 FD_SETSIZE=1024 限制，fd 超界时抛的是 ValueError
    而不是 OSError（旧的 except OSError 兜不住，会把 fd 和僵尸一起漏掉）。
    poll() 没有这个上限，优先用它；非 Linux 环境退回 select。
    """
    poll = getattr(select, "poll", None)
    if poll is not None:
        p = poll()
        p.register(fd, select.POLLIN)
        return lambda timeout: bool(p.poll(int(timeout * 1000)))

    def _wait_select(timeout):
        try:
            return bool(select.select([fd], [], [], timeout)[0])
        except (OSError, ValueError):
            return False
    return _wait_select


def _reap_child(pid):
    """收尸并取退出码；子进程还活着就先杀掉进程组，绝不让 waitpid 永久阻塞。"""
    try:
        done, status = os.waitpid(pid, os.WNOHANG)
    except Exception:      # noqa
        return None
    if not done:
        # pty 已关但进程还在（脚本自己关了 stdout 继续跑）：给 1 秒体面退出
        for _ in range(20):
            time.sleep(0.05)
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except Exception:      # noqa
                return None
            if done:
                break
    if not done:
        _kill_group(pid)
        try:
            _, status = os.waitpid(pid, 0)
        except Exception:      # noqa
            return None
    try:
        return (os.waitstatus_to_exitcode(status)
                if hasattr(os, "waitstatus_to_exitcode") else (status >> 8))
    except Exception:      # noqa
        return None


def _pty_run(job, argv, cwd, sudo=1):
    """按 s2gate 判定运行脚本，采集交互输出和退出码。"""
    try:
        drop = _resolve_drop(sudo)          # 必须在 fork 之前（见 _prepare_script_child）
    except Exception as e:                  # noqa
        with JOB_LOCK:
            JOBS[job]["buf"].extend(
                ("[脚本启动失败] 降权或环境准备失败：%s\n" % e).encode("utf-8", "replace"))
        return 127

    pid, fd = pty.fork()
    if pid == 0:
        try:
            _prepare_script_child(cwd, sudo, drop)
        except Exception as e:  # noqa
            try:
                os.write(2, ("[脚本启动失败] 降权或环境准备失败：%s\n" % e).encode(
                    "utf-8", "replace"))
            except Exception:  # noqa
                pass
            os._exit(127)
        try:
            os.execv(argv[0], argv)
        except Exception:
            os._exit(127)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 120, 0, 0))
    except Exception:
        pass
    with JOB_LOCK:
        JOBS[job]["fd"] = fd
        JOBS[job]["pid"] = pid
        JOBS[job]["phase"] = 2

    rc = None
    try:
        wait_readable = _make_waiter(fd)
        while True:
            if not wait_readable(0.2):
                if JOBS.get(job, {}).get("killed"):
                    _kill_group(pid)
                continue
            try:
                data = os.read(fd, 4096)
            except OSError:
                break
            if not data:
                break
            with JOB_LOCK:
                JOBS[job]["buf"].extend(data)
                if len(JOBS[job]["buf"]) > 65536:
                    del JOBS[job]["buf"][:8192]
    finally:
        # 不管正常结束还是异常，都必须收尸 + 关 fd：漏一次就少一个 fd、
        # 多一个僵尸，常驻服务会一路走到 EMFILE。
        rc = _reap_child(pid)
        try:
            os.close(fd)
        except Exception:      # noqa
            pass
        with JOB_LOCK:
            JOBS[job]["fd"] = None
    return rc


def _prune_jobs(now=None):
    """回收已结束的任务条目。

    JOBS 是「运行中任务的输出缓冲」，不是历史记录：前端启动脚本后关掉页面就
    不再 poll，条目却永久保留，每条最多带着 64 KB 的 buf。应用是常驻服务，
    不清理就只能靠重启释放。按「结束时间超过 TTL」+「总数上限」两条兜。
    """
    now = time.time() if now is None else now
    with JOB_LOCK:
        for key in [k for k, v in JOBS.items()
                    if v.get("done") and now - v.get("t_end", v.get("t", now)) > JOB_TTL]:
            JOBS.pop(key, None)
        if len(JOBS) > JOB_MAX:
            done = sorted((v.get("t_end", v.get("t", 0)), k)
                          for k, v in JOBS.items() if v.get("done"))
            for _, key in done[:len(JOBS) - JOB_MAX]:
                JOBS.pop(key, None)


def start_job(path, builtin=False, remote="", session="", sudo=1):
    """通过网页访问授权后，按 s2gate 判定身份运行脚本并记录任务来源。"""
    _prune_jobs()
    # 毫秒时间戳 + 随机后缀：并发点击或脚本化调用时，同一毫秒内的两次 start
    # 会生成相同 job，后者覆盖前者的 JOBS 条目，两个进程的输出混进同一缓冲。
    job = "j%d-%s" % (int(time.time() * 1000), secrets.token_hex(3))
    with JOB_LOCK:
        JOBS[job] = {"buf": bytearray(), "fd": None, "pid": None,
                     "killed": False, "done": False, "rc": None,
                      "t": time.time(), "phase": 0, "remote": remote, "session": session,
                     "builtin": bool(builtin) or _is_builtin_script(path)}
    def run():
        try:
            run_as = "降权身份" if _sudo_requires_drop(sudo) else "控制台服务权限"
            with JOB_LOCK:
                JOBS[job]["buf"].extend(
                    (u"\n[脚本启动] 以%s执行\n\n" % run_as).encode("utf-8"))
            rc = _pty_run(job, ["/bin/bash", path], os.path.dirname(path), sudo=sudo)
            # 0.0.7.64：运行成功记下「已安装」状态（外置 .sh / .run 默认未安装，
            # 跑成功后清单里转已安装；文件被替换后指纹失配自动回到未安装）。
            if rc == 0:
                try:
                    hwctl.mark_script_installed(path)
                except Exception:          # noqa
                    pass
            # 0.0.7.64：安装成功后不再把 .run 自动搬进已装区/回收站 —— 脚本和
            # 安装包留在清单里显示「已安装」，只有用户手动删除才会进回收站。
            with JOB_LOCK:
                JOBS[job]["rc"] = rc
                JOBS[job]["done"] = True
                JOBS[job]["t_end"] = time.time()   # 回收计时起点（见 _prune_jobs）
            s2gate.log_rc(os.path.dirname(path), os.path.basename(path), job, rc)
        except Exception as e:  # noqa
            with JOB_LOCK:
                JOBS[job]["buf"].extend(("执行异常：%s\n" % e).encode("utf-8"))
                JOBS[job]["done"] = True
                JOBS[job]["rc"] = 1
                JOBS[job]["t_end"] = time.time()

    threading.Thread(target=run, daemon=True).start()
    return job


def script_info(name, scratch=False):
    """按名字取脚本的完整信息（含 builtin 标记）。"""
    for s in hwctl.list_scripts():
        if s["name"] == name:
            return s
    if scratch:                      # 隔离区里的脚本可试跑，但不进列表
        p = os.path.join(script_target_dir(), s2gate.SCRATCH, name)
        if os.path.isfile(p):
            return {"name": name, "path": p, "builtin": False, "scratch": True}
    return None


def script_by_name(name, scratch=False):
    s = script_info(name, scratch)
    return s["path"] if s else None


# ---------------- 控制台访问边界 ----------------
# 控制台只许局域网来。要公网访问必须显式设 S2_ALLOW_ANY_IP=1。
LAN_ONLY = os.environ.get("S2_ALLOW_ANY_IP", "") != "1"



def _is_lan_ip(ip):
    """来源是否本机/局域网。IPv4 私网段 + 回环 + link-local，IPv6 fc00::/7 与 fe80::/10。"""
    ip = (ip or "").strip()
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    if ip in ("", "127.0.0.1", "::1"):
        return True
    parts = ip.split(".")
    if len(parts) == 4:
        try:
            a, b = int(parts[0]), int(parts[1])
        except Exception:
            return False
        if a in (10, 127):
            return True
        if a == 192 and b == 168:
            return True
        if a == 172 and 16 <= b <= 31:
            return True
        if a == 169 and b == 254:
            return True
        return False
    low = ip.lower()
    return low.startswith(("fc", "fd", "fe8", "fe9", "fea", "feb"))


AUDIT_LOCK = threading.Lock()
AUDIT_LIMIT = 2 * 1024 * 1024
AUDIT_BACKUPS = 5                # 轮转保留 audit.log.1 … .5，最多丢最老的一份
ACCESS_LOCK = threading.Lock()
ACCESS_SESSIONS = {}             # random cookie -> source IP and expiry
ACCESS_FAILS = {}                # source IP -> failed access-token timestamps
ACCESS_COOKIE = "s2access"
ACCESS_TTL = 12 * 60 * 60
ACCESS_FAIL_LIMIT = 8
ACCESS_FAIL_WINDOW = 300


def _same_secret(left, right):
    return secrets.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


def _rotate_audit(target):
    """把 audit.log 滚成 .1 … .AUDIT_BACKUPS，最老的一份丢弃。

    旧实现是达到上限就把文件截断为 0：2 MB 之前的记录一次性消失，只留一条
    rotation 记录，事后完全无法追溯「谁在什么时候执行过 root 脚本」。
    改成逐级 rename 后，最多丢最老的那一份。

    调用方必须持 AUDIT_LOCK；这里只动路径，不持有已打开的 fd。
    """
    for i in range(AUDIT_BACKUPS, 0, -1):
        src = target if i == 1 else "%s.%d" % (target, i - 1)
        dst = "%s.%d" % (target, i)
        try:
            if os.path.exists(src):
                os.replace(src, dst)
        except OSError:
            pass


def _audit_event(event, path, remote, actor="none"):
    """Append a bounded audit record; never include request bodies or query strings."""
    record = json.dumps({"time": int(time.time()), "event": event,
                         "path": path, "remote": remote, "actor": actor},
                        ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
    target = os.path.join(VAR_DIR, "audit.log")
    with AUDIT_LOCK:
        try:
            os.makedirs(VAR_DIR, mode=0o700, exist_ok=True)
            # 先按路径判大小、需要就轮转，再打开文件写。
            # 轮转要 rename，拿着 fd 做 rename 在 Linux 上会写进旧 inode，
            # 顺序很容易搞错；拆成「先滚、后开」两步最不容易出错。
            rotated = False
            try:
                if os.path.getsize(target) >= AUDIT_LIMIT:
                    _rotate_audit(target)
                    rotated = True
            except OSError:
                pass
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(target, flags, 0o600)
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    return
                if os.name == "posix":
                    os.fchmod(fd, 0o600)
                if rotated:
                    os.write(fd, b'{"event":"rotation"}\n')
                os.write(fd, record)
            finally:
                os.close(fd)
        except OSError:
            pass


# ---------------- HTTP ----------------
class BoundedHTTPServer(ThreadingHTTPServer):
    """每个连接一个线程，但用信号量卡住并发上限。

    `ThreadingHTTPServer` 默认 `daemon_threads=True`、`request_queue_size=5`，
    且**没有并发上限**：几百个连接就是几百个线程（默认 8 MB 虚拟栈），在 4 GB
    的 RK3568 上是可观的虚拟内存与调度开销；backlog 5 在突发时还会直接丢连接。

    拿不到槽位时等待而不是丢弃——丢连接只会让人以为是网络坏了。
    等待期间每 0.2 秒看一眼 `_closing`，保证 shutdown() 不会被卡住的 accept 拖住。
    """

    MAX_WORKERS = 64
    request_queue_size = 64

    def __init__(self, *a, **kw):
        self._slots = threading.BoundedSemaphore(self.MAX_WORKERS)
        self._closing = False
        ThreadingHTTPServer.__init__(self, *a, **kw)

    def shutdown(self):
        self._closing = True
        ThreadingHTTPServer.shutdown(self)

    def process_request(self, request, client_address):
        while not self._slots.acquire(0.2):
            if self._closing:
                self.shutdown_request(request)
                return
        try:
            ThreadingHTTPServer.process_request(self, request, client_address)
        except Exception:
            # 线程起不来（EMFILE / EAGAIN）时槽位必须还回去，否则会一路漏到 0
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            ThreadingHTTPServer.process_request_thread(self, request, client_address)
        finally:
            self._slots.release()


class Handler(BaseHTTPRequestHandler):
    server_version = "S2HW/1.0"
    # 单次 socket 读的上限。没有它，客户端声明了 Content-Length 却不发数据时
    # 处理线程会一直挂在 rfile.read 上（慢速攻击的经典手法）。
    timeout = 15

    def log_message(self, fmt, *args):  # 精简访问日志
        sys.stderr.write("[%s] %s\n" % (time.strftime("%F %T"), fmt % args))

    # ---- helpers ----
    def _session_token(self):
        for part in (self.headers.get("Cookie", "") or "").split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == ACCESS_COOKIE:
                return urllib.parse.unquote(value)[:128]
        return ""

    def _drain_body(self):
        """响应之前把还没读的请求体读掉。

        HTTP/1.0 下响应完就 close；如果请求体仍留在内核接收缓冲里，Windows 会发
        RST 而不是 FIN，客户端可能拿不到响应（WinError 10053 / ConnectionAborted）。
        401 / 403 这类早退路径最容易踩到：它们根本没读过 body。
        只读 Content-Length 声明的字节数，最多 512 KB，与 _body() 的上限一致。
        """
        if getattr(self, "_body_consumed", True):
            return
        self._body_consumed = True
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            return
        left = max(0, min(n, 512 * 1024))
        # 只给 drain 一个很短的超时：正常情况下 body 早已到达，read 立即返回；
        # 声明了长度却不发数据的客户端最多占用线程 0.3 秒，不会被当成挂起点。
        try:
            old_timeout = self.connection.gettimeout()
        except OSError:
            old_timeout = None
        try:
            self.connection.settimeout(0.3)
            while left > 0:
                chunk = self.rfile.read(min(left, 65536))
                if not chunk:
                    break
                left -= len(chunk)
        except Exception:      # noqa
            self.close_connection = True
        finally:
            try:
                self.connection.settimeout(old_timeout)
            except OSError:
                pass

    def _json(self, obj, code=200, headers=None):
        self._drain_body()
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _access_ok(self):
        remote = self.client_address[0] if self.client_address else ""
        if not ACCESS_TOKEN:
            # fail-closed：口令缺失（旧配置 / 环境变量没传）时绝不当成「免鉴权」。
            # 此时进程只监听 127.0.0.1（见 main），这里再按来源兜一层，
            # 免得将来有人改了绑定地址就把整个局域网放进来。
            return remote in ("127.0.0.1", "::1")
        sid = self._session_token()
        now = time.time()
        with ACCESS_LOCK:
            for key in [k for k, v in ACCESS_SESSIONS.items() if v[1] <= now]:
                ACCESS_SESSIONS.pop(key, None)
            session = ACCESS_SESSIONS.get(sid)
            return bool(session and session[0] == remote and session[1] > now)

    def _access_denied(self):
        if self.path.split("?", 1)[0].startswith("/api/"):
            self._json({"ok": False, "code": "access_required", "access_required": True,
                        "msg": "请先输入控制台访问口令"}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()

    def _access_login_page(self):
        # 手机端直接显示密码输入框：连 3D 查看器代码都不下发（约 1MB three.js），
        # 桌面端保持原有 3D 登录页。?mobile=1 / ?desktop=1 供人工切换与验收。
        mobile = _is_mobile_login(self.headers)
        q = urllib.parse.urlsplit(self.path).query
        if re.search(r"(?:^|&)mobile=1(?:&|$)", q):
            mobile = True
        elif re.search(r"(?:^|&)desktop=1(?:&|$)", q):
            mobile = False
        if mobile:
            # 先把只有几 KB 的手机密码页发出去，再起后台线程预热传感器/状态快照：
            # 快照采集要跑 hwctl（A55 上要抢 CPU），排在响应之后手机首屏更快出框。
            self._send_login_html(_mobile_login_html())
            _warm_login_snapshot()
            return
        # 登录页一到，后台先采一份传感器/状态快照：用户输入口令的这几秒
        # 正好用来预热数据，登录后首帧 /api/sensor 与 /api/state 直接命中。
        # 起线程这一步本身也节流（见 _warm_login_snapshot），绝不阻塞登录页响应。
        _warm_login_snapshot()
        html = _desktop_login_html()
        self._send_login_html(html)

    def _send_login_html(self, html):
        """登录页统一发送口：桌面 3D 版与手机密码版共用同一组安全响应头。

        登录页支持 gzip：桌面内联 three.js 约 1MB，gzip 后约 250KB，慢网
        首屏收益明显；手机页虽小，同一套逻辑也一并压缩。no-store 保持不变。
        """
        accept = self.headers.get("Accept-Encoding", "").lower()
        # 阈值按 UTF-8 字节数算。len(str) 是字符数，中文 1 字符占 3 字节，
        # 手机页 3,457 字节 / 约 1,200 字符正好卡在阈值附近，按字符判断会误判。
        try:
            html_bytes = html.encode("utf-8")
        except AttributeError:          # 已经是 bytes 的调用方
            html_bytes = html
        use_gzip = "gzip" in accept and len(html_bytes) > 1024
        body = _gzip_login_html(html) if use_gzip else html
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

    def _access_login(self, body):
        remote = self.client_address[0] if self.client_address else ""
        now = time.time()
        if not ACCESS_TOKEN:
            # 口令缺失是配置故障，不是「输错了」：此时进程只监听 127.0.0.1，
            # 局域网这边永远登不进来。给出可操作的说明，别让人一直试口令。
            return self._json({
                "ok": False, "code": "no_token",
                "msg": "未设置访问口令：请到应用设置里设置 6-64 位口令，"
                       "或在本机通过 127.0.0.1 打开控制台"}, 503)
        with ACCESS_LOCK:
            recent = [t for t in ACCESS_FAILS.get(remote, ()) if now - t < ACCESS_FAIL_WINDOW]
            if recent:
                ACCESS_FAILS[remote] = recent
            else:
                ACCESS_FAILS.pop(remote, None)
            locked = len(recent) >= ACCESS_FAIL_LIMIT
        if locked:
            return self._json({"ok": False, "msg": "尝试次数过多，请 5 分钟后再试"}, 429)
        got = str(body.get("token", "")) if isinstance(body, dict) else ""
        if not ACCESS_TOKEN or not _same_secret(got, ACCESS_TOKEN):
            with ACCESS_LOCK:
                ACCESS_FAILS.setdefault(remote, []).append(now)
            _audit_event("access:fail", "/api/access/login", remote)
            return self._json({"ok": False, "msg": "访问口令不正确"}, 401)
        with ACCESS_LOCK:
            ACCESS_FAILS.pop(remote, None)
            if len(ACCESS_SESSIONS) >= 512:
                for key in [k for k, v in ACCESS_SESSIONS.items() if v[1] <= now]:
                    ACCESS_SESSIONS.pop(key, None)
            sid = secrets.token_urlsafe(32)
            ACCESS_SESSIONS[sid] = (remote, now + ACCESS_TTL)
        _audit_event("access:success", "/api/access/login", remote)
        return self._json({"ok": True}, headers={
            "Set-Cookie": "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Strict"
                          % (ACCESS_COOKIE, sid, ACCESS_TTL)})

    def _write_origin_ok(self):
        site = self.headers.get("Sec-Fetch-Site", "")
        if site:
            return site in ("same-origin", "none")
        origin = self.headers.get("Origin")
        if not origin:
            return True  # Non-browser clients still need a valid web access session.
        try:
            parsed = urllib.parse.urlsplit(origin)
        except ValueError:
            return False
        if (parsed.scheme not in ("http", "https") or parsed.username is not None
                or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
            return False
        # Forwarding headers are client-controlled unless a trusted proxy strips and
        # rewrites them. This service has no trusted-proxy configuration, so do not
        # use X-Forwarded-Host as an alternate same-origin authority.
        return parsed.netloc.lower() == self.headers.get("Host", "").lower()

    def _body(self):
        self._body_error = None
        if (self.headers.get("Transfer-Encoding", "") or "").strip().lower() not in ("", "identity"):
            self.close_connection = True
            self._body_error = 400
            return {}
        try:
            n = int(self.headers.get("Content-Length", 0) or 0)
        except (TypeError, ValueError):
            self.close_connection = True
            self._body_error = 400
            return {}
        if n < 0:
            self.close_connection = True
            self._body_error = 400
            return {}
        if n > 512 * 1024:
            self.close_connection = True
            self._body_error = 413
            return {}
        if not n:
            self._body_consumed = True
            return {}
        raw = self.rfile.read(n)
        # 读走过多少都算「已消费」：再 drain 一次会去等永远不会来的字节
        self._body_consumed = True
        if len(raw) != n:
            self.close_connection = True
            self._body_error = 400
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except Exception:
            self._body_error = 400
            return {}
        if not isinstance(obj, dict):
            self._body_error = 400
            return {}
        return obj

    def _require_scope(self, scope):
        if not self._access_ok():
            self._access_denied()
            return False
        remote = self.client_address[0] if self.client_address else ""
        _audit_event("authz:allow", urllib.parse.urlsplit(self.path).path,
                     remote, "web-access:" + scope)
        return True

    def _lan_denied(self):
        """控制台只许局域网/本机来。默认开启；S2_ALLOW_ANY_IP=1 才放开。"""
        if not LAN_ONLY:
            return False
        ip = self.client_address[0] if self.client_address else ""
        if _is_lan_ip(ip):
            return False
        self._json({"ok": False, "code": "lan_only",
                    "msg": "控制台只允许局域网访问（本次来源 %s）。"
                           "确实需要公网访问：设置环境变量 S2_ALLOW_ANY_IP=1 后重启应用。" % ip}, 403)
        return True

    def _static(self, path):
        if path == "/" or path == "":
            path = "/index.html"
        rel = path.lstrip("/").split("?")[0]
        if ".." in rel:
            self.send_error(403)
            return
        if rel.startswith("cards/"):
            self._card_static(rel[len("cards/"):])
            return
        full = os.path.join(PUBLIC, rel)
        if not os.path.isfile(full):
            # 前端路由回退到 index.html：rel 必须同步，否则 gzip 缓存键与实际
            # 返回内容不一致（会把 index.html 的字节标成别的资源名）。
            rel = "index.html"
            full = os.path.join(PUBLIC, rel)
        ctype = "text/html; charset=utf-8"
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        elif full.endswith(".svg"):
            ctype = "image/svg+xml"
        # Versioned JS/CSS URLs are immutable per query version; long-lived
        # caching avoids retransferring the UI bundle on repeat mobile visits.
        # HTML and unversioned assets still revalidate so releases take effect.
        versioned_asset = (
            os.path.splitext(full)[1] in (".js", ".css")
            and re.search(r"(?:^|&)v=[0-9A-Za-z._-]+(?:&|$)", urllib.parse.urlsplit(self.path).query)
        )
        # index.html 无版本号但每次都由服务端读取，39KB 预压缩后约 12KB，
        # 登录后首屏少传三分之二；缓存策略仍是 no-cache，升级照样即时生效。
        gzip_ok = (versioned_asset or rel == "index.html")
        # 不再要求 rel 已在 GZIP_STATIC：后台预热可能还没跑到，现场兜底会补压。
        # 仅当客户端接受 gzip 且该资源确实可压缩（文件存在）时才发压缩响应。
        wants_gzip = gzip_ok and "gzip" in self.headers.get("Accept-Encoding", "").lower()
        data = None
        if wants_gzip:
            data = _gzip_static_for(rel)
        use_gzip = data is not None
        if not use_gzip:
            with open(full, "rb") as f:
                data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header(
            "Cache-Control",
            "private, max-age=31536000, immutable" if versioned_asset else "no-cache",
        )
        self.end_headers()
        self.wfile.write(data)

    def _card_static(self, rel):
        """/cards/<id>/<file> —— 只服务已安装卡片目录内的静态资源。"""
        parts = rel.split("/")
        if len(parts) < 2 or not CARD_ID_RE.match(parts[0]):
            self.send_error(404)
            return
        d = card_dir(parts[0])
        fn = "/".join(parts[1:])
        # 0.0.3.1 路径穿越加固：原判断只挡 ".."，若 fn 以 / 开头，
        # os.path.join(d, "/etc/x.js") 会丢弃 d 直接落到绝对路径。
        # 归一化 + lstrip("/") 后再用 realpath 确认仍落在卡片目录内。
        fn = os.path.normpath(fn).lstrip("/")
        if not d or fn.startswith("..") or os.path.isabs(fn) or ".." in fn.split(os.sep) or not fn.endswith(CARD_FILE_OK):
            self.send_error(404)
            return
        full = os.path.join(d, fn)
        try:
            root_real = os.path.realpath(d)
            full_real = os.path.realpath(full)
            if os.path.commonpath([root_real, full_real]) != root_real:
                self.send_error(404)
                return
        except (ValueError, OSError):
            self.send_error(404)
            return
        if not os.path.isfile(full):
            self.send_error(404)
            return
        if full.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif full.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif full.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        elif full.endswith(".png"):
            ctype = "image/png"
        else:
            ctype = "image/svg+xml"
        with open(full, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ---- GET ----
    def do_GET(self):
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        if path == "/login":
            self._access_login_page()
            return
        if path == "/favicon.ico" and not self._access_ok():
            # 未登录时浏览器自动请求的 favicon：直接 204。原来会 302 到 /login，
            # 让浏览器白下载一遍整张登录页当图标，手机上白白多花一个来回。
            self.send_response(204)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if path == "/api/access/state":
            self._json({"ok": True, "enabled": bool(ACCESS_TOKEN),
                        "authenticated": self._access_ok()})
            return
        # 首屏加速：版本化的 UI 静态资产（?v=）是公开样式/脚本，不含任何数据或口令，
        # 允许在登录页阶段预取。这样用户输入口令的几秒里浏览器已把首屏 CSS/JS 下载并
        # 缓存（immutable），登录后跳转立即可用；/api/* 与主页面 HTML 仍严格鉴权。
        preloadable = (re.search(r"(?:^|&)v=[0-9A-Za-z._-]+(?:&|$)", urllib.parse.urlsplit(self.path).query)
                       and os.path.splitext(path)[1].lower() in (".css", ".js", ".png", ".svg"))
        if not self._access_ok() and not preloadable:
            # 手机端首访首页：直接把只有几 KB 的密码页当首页返回（200），
            # 省掉 302 → /login 的一次完整往返——弱网/远程访问下这一步常是几百毫秒。
            # 桌面端仍走 302（3D 页较大，保持原跳转语义与测试口径）。
            if path in ("/", "/index.html") and _is_mobile_login(self.headers):
                self._access_login_page()
                return
            self._access_denied()
            return
        if not path.startswith("/api/"):
            self._static(path)
            return
        if path == "/api/state":
            self._json(hw_call("status", {}))
        elif path == "/api/sensor":
            # 0.0.2.9 统一走 hw_call：root/agent 两条路径都经 dispatch 的异常兜底，
            # 非 root 无 agent 时走下方 readonly 兜底，不再裸调导致 500。
            self._json(hw_call("sensor", {}))
        elif path == "/api/log":
            name = self.path.split("name=")[-1].split("&")[0] if "name=" in self.path else "app"
            self._json(hw_call("logs", {"name": name}))
        elif path == "/api/script/poll":
            job = self.path.split("job=")[-1].split("&")[0] if "job=" in self.path else ""
            with JOB_LOCK:
                info = JOBS.get(job)
                if not info:
                    self._json({"ok": True, "data": "", "done": True, "rc": None})
                    return
                if (info.get("remote") != (self.client_address[0] if self.client_address else "")
                        or not _same_secret(info.get("session", ""), self._session_token())):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
                data = bytes(info["buf"])
                info["buf"].clear()
            self._json({"ok": True, "data": data.decode("utf-8", errors="replace"),
                        "done": info["done"], "rc": info["rc"]})
        elif path == "/api/script/get":
            name = os.path.basename(urllib.parse.unquote(
                self.path.split("name=")[-1].split("&")[0])).replace("..", "")
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "读取失败：%s" % e})
                return
            self._json({"ok": True, "name": name, "content": content,
                        "size": os.path.getsize(p),
                        "builtin": _is_builtin_script(p)})
        elif path == "/api/cards":
            self._json(cards_payload())
        elif path == "/api/update/log":
            # 升级安装日志尾部 + 阶段标记（安装/启动退出码、是否结束、回滚结果）
            info = hwctl.update_log_info()
            self._json({"ok": True, "log": info.get("log", ""),
                        "done": bool(info.get("done")),
                        "install_rc": info.get("install_rc"),
                        "start_rc": info.get("start_rc"),
                        "rolled_back": bool(info.get("rolled_back")),
                        "rollback_running": bool(info.get("rollback_running")),
                        "rollback_msg": info.get("rollback_msg", ""),
                        "error": info.get("error", ""),
                        "result": info.get("result", {})})
        elif path == "/api/script/gate":
            # 脚本网关状态：开关、领证表、日志尾巴（脚本网关-1.0.0）
            base = script_target_dir()
            table = s2gate.load_allow(base)
            lp = s2gate.EXEC_LOG if os.path.isfile(s2gate.EXEC_LOG) else s2gate.log_file(base)
            tail = []
            try:
                with open(lp, "r", encoding="utf-8", errors="replace") as f:
                    tail = f.read().splitlines()[-20:]
            except Exception:
                pass
            self._json({"ok": True, "data": {
                "enabled": s2gate.enabled(),
                "user": s2gate.GATE_USER,
                "allow_count": len(table),
                "allow": {k: {"sudo": v.get("sudo", 1), "flags": v["flags"],
                              "sha": v["sha"][:16]} for k, v in table.items()},
                "log_path": lp,
                "log_tail": tail,
            }})
        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)

    # ---- POST ----
    def do_POST(self):
        # 早退路径（401/403）不会读 body，_json 出响应前要先把剩下的读掉，
        # 否则 close 时内核缓冲区还有数据，Windows 会回 RST（见 _drain_body）。
        self._body_consumed = False
        if self._lan_denied():
            return
        path = self.path.split("?")[0]
        if not self._write_origin_ok():
            self.close_connection = True
            self._json({"ok": False, "code": "cross_site", "msg": "拒绝跨站写请求"}, 403)
            return
        if self.headers.get("X-S2-Request") != "1":
            self.close_connection = True
            self._json({"ok": False, "code": "missing_request_header",
                        "msg": "请求缺少安全校验头"}, 403)
            return

        if path != "/api/access/login" and not self._access_ok():
            self._access_denied()
            return

        if path == "/api/script/upload":
            if not self._require_scope("scripts"):
                return
            # 原始字节上传（.run 自解压安装包含二进制负载，必须最先读请求体。
            # 不能用 _body()：它会把 body 读空并做 JSON 解析，破坏二进制内容。）
            # 1.0.0 起过脚本网关：协议声明 + 语法闸 + 大小上限 + ?scratch=1 隔离区。
            qs = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            name = os.path.basename(urllib.parse.unquote(qs.get("name", [""])[0])).replace("..", "")
            if not name:
                self._json({"ok": False, "code": "no_name", "msg": "缺少 name"})
                return
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            # 0.0.3.1：内置脚本名是受信任的 root 脚本标识，随包自带且 UI 只读。
            # 若允许上传同名文件覆盖，LAN 内任意客户端即可免口令写入并以 root 执行。
            # 上传/保存一律拒绝内置保留名（隔离区 scratch 同样拒绝，避免发布时进入信任链）。
            if name in BUILTIN_SCRIPT_NAMES:
                self._json({"ok": False, "code": "builtin_name",
                            "msg": "「%s」是内置保留脚本（随包自带、只读），不能上传覆盖" % name})
                return
            if (self.headers.get("Transfer-Encoding", "") or "").strip().lower() not in ("", "identity"):
                self.close_connection = True
                self._json({"ok": False, "msg": "不支持分块上传"}, 400)
                return
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
            except (TypeError, ValueError):
                self.close_connection = True
                self._json({"ok": False, "msg": "上传长度无效"}, 400)
                return
            if n <= 0:
                self._json({"ok": False, "code": "empty", "msg": "空文件"})
                return
            if n > s2gate.MAX_UPLOAD:
                self.close_connection = True
                self._json({"ok": False, "code": "too_big",
                            "msg": "超过 %d KB 上限" % (s2gate.MAX_UPLOAD // 1024)}, 413)
                return
            raw = self.rfile.read(n)
            self._body_consumed = True
            if len(raw) != n:
                self.close_connection = True
                self._json({"ok": False, "msg": "上传数据不完整"}, 400)
                return
            base = script_target_dir()
            scratch = str(qs.get("scratch", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            # 拖入即比对版本：同名模块已在这台机器上（已装 / 清单里 / 待安装区）时，
            # 不比就盖等于"拿旧的把新的顶掉"。不更新就把判断权交回用户 ——
            # 前端弹一句确认，用户认了才带 force=1 重传。
            force = str(qs.get("force", ["0"])[0]).lower() in ("1", "true", "yes", "on")
            incoming = s2pkg_ver_bytes(raw)
            ex = _mod_existing(name) if not scratch else None
            up_from = ""
            if not scratch and incoming and ex and ex["ver"]:
                c = s2ver_cmp(incoming, ex["ver"])
                if c == 0:
                    # 同版本且逐字节一致，而且它本来就在清单里：这份已经在这儿了，
                    # 不用再问一遍也不用重放。已装/待安装区里那份不适用 —— 那正是
                    # 用户想重新放回清单的情况，得让他自己确认覆盖。
                    try:
                        same = (ex["where"] == "清单"
                                and s2gate.sha256_file(ex["path"]) == s2gate.sha256_bytes(raw))
                    except Exception:
                        same = False
                    if same:
                        self._json({"ok": True,
                                    "msg": "「%s」已在%s（v%s），内容完全一致，不需要再放一遍"
                                           % (name, ex["where"], ex["ver"]),
                                    "scripts": hwctl.list_scripts()})
                        return
                if c > 0:
                    up_from = ex["ver"]
                elif not force:
                    self._json({"ok": False, "code": "ver_not_newer", "need_confirm": True,
                                "cmp": {"name": name, "new_ver": incoming,
                                        "old_ver": ex["ver"], "where": ex["where"]},
                                "msg": "「%s」已有%s的 v%s，这次拖入的是 v%s，不是更新的版本。"
                                       "要用这份覆盖 v%s 吗？" % (
                                           name, ex["where"], ex["ver"], incoming, ex["ver"])})
                    return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=scratch)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            if up_from:
                msg = "已升级 %s：v%s → v%s（%s）" % (
                    os.path.basename(dst), up_from, incoming, detail)
            elif ex and incoming and s2ver_cmp(incoming, ex["ver"]) == 0:
                msg = "已用 v%s 覆盖%s那份（%s）" % (incoming, ex["where"], detail)
            else:
                msg = "已保存 %s（%s）" % (os.path.basename(dst), detail)
            self._json({"ok": True, "msg": msg,
                        "gate": {"code": code, "detail": detail, "scratch": scratch},
                        "scripts": hwctl.list_scripts()})
            return

        if self.headers.get("Content-Type", "").split(";")[0].strip().lower() != "application/json":
            self.close_connection = True
            self._json({"ok": False, "msg": "请求必须使用 JSON 格式"}, 415)
            return

        body = self._body()
        if self._body_error:
            self._json({"ok": False, "msg": "请求体格式错误" if self._body_error == 400 else "请求体过大"},
                       self._body_error)
            return

        # 网页会话统一授权；脚本输入、终止还需核对任务来源。
        if path == "/api/access/login":
            pass
        elif path == "/api/script/start":
            name = os.path.basename(str(body.get("name", ""))) if isinstance(body, dict) else ""
            info = script_info(name, scratch=bool(body.get("scratch"))) if name else None
            required = "control" if info and info.get("builtin") else "scripts"
            if not self._require_scope(required):
                return
        elif path == "/api/script/write":
            job = str(body.get("job", "")) if isinstance(body, dict) else ""
            with JOB_LOCK:
                info = JOBS.get(job) if job else None
                if (info and (info.get("remote") != (self.client_address[0] if self.client_address else "")
                              or not _same_secret(info.get("session", ""), self._session_token()))):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
            if info and not self._require_scope("control" if info.get("builtin") else "scripts"):
                return
        elif path == "/api/script/kill":
            job = str(body.get("job", "")) if isinstance(body, dict) else ""
            with JOB_LOCK:
                info = JOBS.get(job) if job else None
                if (info and (info.get("remote") != (self.client_address[0] if self.client_address else "")
                              or not _same_secret(info.get("session", ""), self._session_token()))):
                    self._json({"ok": False, "msg": "任务属于另一访问来源"}, 403)
                    return
                builtin_job = bool(info and info.get("builtin"))
            if not self._require_scope("control" if builtin_job else "scripts"):
                return
        elif path.startswith("/api/script/"):
            if not self._require_scope("scripts"):
                return
        elif path == "/api/hw":
            op = body.get("op") if isinstance(body, dict) else None
            if op not in ("status", "sensor", "hwinfo", "logs", "schedule_info"):
                if not self._require_scope("control"):
                    return
        elif path == "/api/cards/run":
            if not self._require_scope("control"):
                return
        elif path.startswith(("/api/cards/", "/api/modules/", "/api/installed/")) or path == "/api/restart":
            if not self._require_scope("control"):
                return
        else:
            if not self._require_scope("control"):
                return

        if path == "/api/cards/activate":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            lock = body.get("lock")          # None=不变 / True=锁定 / False=解锁
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # locked 只当展示字段，不再拦切换：当前前端没有任何加锁/解锁手势
            # （1.0.2 的"双击锁卡"没随包移植），拿它拦住切换只会让旧版本留下的
            # locked 把整个子类钉死在一张卡上，用户既切不走也删不掉。
            # 带 lock 指令的请求照写照存（协议保留），只是不再据此拒绝请求。
            if lock is True:
                _sub_state_set(st, g["subclass"], active=cid, locked=cid)
            elif lock is False:
                _sub_state_set(st, g["subclass"], active=cid, locked="")
            else:
                _sub_state_set(st, g["subclass"], active=cid,
                               locked=(cid if cur_lk == cid else ""))
            _cards_state_write(st)
            msg = "已切到「%s」" % m["title"]
            if lock is True:
                msg = "已锁定「%s」" % m["title"]
            elif lock is False:
                msg = "已解锁「%s」" % m["title"]
            if not m.get("builtin"):
                sh = os.path.join(card_dir(cid) or "", "activate.sh")
                if os.path.isfile(sh) and lock is None:
                    try:
                        r = subprocess.run(["/bin/bash", sh, g["subclass"]],
                                           capture_output=True, timeout=20)
                        if r.returncode != 0:
                            msg += "（激活脚本返回 %d）" % r.returncode
                    except subprocess.TimeoutExpired:
                        msg += "（激活脚本超时）"
            self._json({"ok": True, "msg": msg, "data": cards_payload()["data"]})

        elif path == "/api/cards/remove":
            cid = str(body.get("id", ""))
            hit = cards_find(cid)
            if not hit:
                self._json({"ok": False, "msg": "卡片不存在"})
                return
            g, m = hit
            if m.get("builtin"):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置卡片是底卡，不能移除（移除后这个子类就没有任何实现了）"})
                return
            st = _cards_state_read()
            cur_id, cur_lk = _sub_state(st, g["subclass"])
            # 不再因为"这张卡被锁"拒绝移除：界面没有解锁手势，锁只会让卡片永远删不掉，
            # 于是"把卡片全部删掉、整块卡片位隐藏"这条口径根本无法达成。locked 照旧
            # 在移除后顺手清掉（见下面 _sub_state_set 的 locked 参数）。
            # 先把卡片本体搬到待安装区（真退位），搬不动才退回"只记账隐藏"。
            moved, note = _card_move_to_pending(cid)
            off = _cards_disabled(st)
            if cid not in off:
                off.append(cid)
            _cards_disabled_set(st, off)
            if cur_id == cid:
                rest = [x["id"] for x in g["members"] if x["id"] != cid]
                _sub_state_set(st, g["subclass"], active=(rest[0] if rest else ""),
                               locked=(cur_lk if cur_lk in rest else ""))
            _cards_state_write(st)
            extra = _after_card_removed(g["subclass"])
            self._json({"ok": True,
                        "msg": "已从「%s」的卡片位移除：%s%s" % (g["subclass"], note, extra),
                        "pending": bool(moved),
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/install":
            # 待安装区 → 卡片位（脚本清单里点「待安装」条目走这里）
            cid = str(body.get("id", ""))
            ok, msg = _card_install_from_pending(cid)
            self._json({"ok": ok, "msg": msg,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/discard":
            # 待安装区的条目被右键「丢弃」：真的删掉本体，这一步不可恢复
            cid = str(body.get("id", ""))
            if not CARD_ID_RE.match(cid or ""):
                self._json({"ok": False, "msg": "卡片 id 不合法"})
                return
            d = os.path.join(CARDS_PENDING, cid)
            if not os.path.isdir(d):
                self._json({"ok": False, "msg": "待安装区里没有这张卡"})
                return
            try:
                shutil.rmtree(d)
            except Exception as e:  # noqa
                self._json({"ok": False, "msg": "丢弃失败：%s" % e})
                return
            self._json({"ok": True, "msg": "已丢弃待安装的卡片「%s」（本体已删除）" % cid,
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/cards/restore":
            # 兼容旧调用：待安装区里有本体就装回来，没有就只清移除记忆。
            cid = str(body.get("id", ""))
            if os.path.isdir(os.path.join(CARDS_PENDING, cid)):
                ok, msg = _card_install_from_pending(cid)
                self._json({"ok": ok, "msg": msg, "data": cards_payload()["data"],
                            "scripts": hwctl.list_scripts()})
                return
            st = _cards_state_read()
            off = [x for x in _cards_disabled(st) if x != cid]
            _cards_disabled_set(st, off)
            _cards_state_write(st)
            self._json({"ok": True, "msg": "已恢复「%s」" % cid,
                        "data": cards_payload()["data"],
                        "scripts": hwctl.list_scripts()})


        elif path == "/api/cards/run":
            self._json(card_run(str(body.get("id", "")), str(body.get("op", "")),
                                body.get("params") or {}))

        # 0.0.3.4：此处原为独立的 `if`，导致上面整条 cards/* elif 链命中后
        # 不 return、继续穿透到本链末端 else 再写一次 404 —— 真机每个 cards/run
        # 请求都产生 200 + 404 两条响应日志（BaseHTTPRequestHandler 允许写两次头，
        # 客户端只认第一次，但日志噪音+多余响应确实存在）。改为 elif 并成单一链，
        # 命中任一分支即不再落到 else，消除双写。
        elif path == "/api/hw":
            self._json(hw_call(body.get("op", ""), body.get("params", {})))

        elif path == "/api/script/save":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            content = body.get("content", "")
            if not (name.endswith(".sh") or name.endswith(".run")):
                name += ".sh"
            # 0.0.3.1：与上传同口径，禁止保存覆盖内置保留名（免口令 root 执行凭据）
            if name in BUILTIN_SCRIPT_NAMES:
                self._json({"ok": False, "code": "builtin_name",
                            "msg": "「%s」是内置保留脚本（随包自带、只读），不能保存覆盖" % name})
                return
            # 同一道闸：文本保存也走协议声明 + 语法校验（.run 二进制负载不走这里）
            raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            base = script_target_dir()
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, dst = s2gate.stage(base, name, raw, scratch=False)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "脚本网关拦截：%s" % detail,
                            "hint": "头 5 行内加 #S2PKG:type=patch ver=1.0.0 root=1；.sh 要能过 bash -n"})
                return
            self._json({"ok": True,
                        "msg": "已保存 %s（%s）" % (os.path.basename(dst), detail),
                        "gate": {"code": code, "detail": detail},
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/analyze":
            # 未知脚本跑之前先看它会动什么。自家 #S2PKG 安装包直接给 level 0。
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False, "msg": "待安装区里的条目不是可执行脚本"})
                return
            lv, lb, items = s2gate.risk(info["path"], builtin=bool(info.get("builtin")))
            self._json({"ok": True, "name": nm, "level": lv, "label": lb,
                        "items": items, "need_yes": lv >= 1})

        elif path == "/api/script/start":
            nm = os.path.basename(str(body.get("name", "")))
            info = script_info(nm, scratch=bool(body.get("scratch")))
            if not info:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 待安装区里的条目不是"可执行脚本"：卡片/模块目录不是脚本，安装包也得先装回
            # 清单再跑 —— 直接从待安装区执行，它就装成功了却还留在待安装区，又变成两条同名。
            if info.get("kind") in ("card", "patchmod", "module"):
                self._json({"ok": False,
                            "msg": "「%s」在待安装区：先右键「装回」回到清单/模块区，再来运行" % nm})
                return
            p = info["path"]
            base = os.path.dirname(p)
            # 只认名单（hwctl.list_scripts() 已按 BUILTIN_SCRIPT_NAMES 标好）。
            # 这里原先还有一条 `or (base == SCRIPTS_DIR)` 的按目录兜底 —— 那是同一个坑的
            # 第三处残留：外来脚本一旦搬迁失败留在内置区，列表里标"外置可删"，
            # 执行时却被判成 builtin 用 root 直跑，两份判定又打架。
            builtin = bool(info.get("builtin"))
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, sudo = s2gate.check_file(p, base, builtin=builtin)
            if not ok:
                self._json({"ok": False, "code": code,
                            "msg": "这个文件不能直接跑：%s" % detail,
                            "hint": "脚本得是完整的 Shell 脚本；安装包要是应用自己打包的那种"})
                return
            # 登录网页访问口令后操作；不再二次询问设备系统密码。
            remote = self.client_address[0] if self.client_address else ""
            session = self._session_token()
            # 未知脚本动手前确认：自家 #S2PKG 安装包和只读脚本不问；
            # 会改系统 / 夹带二进制的，要前端带着用户亲手敲的 yes（confirm=yes）才放行。
            lv, lb, items = s2gate.risk(p, builtin=builtin)
            confirmed = str(body.get("confirm", "")) == "yes"
            if lv >= 1 and not confirmed:
                self._json({"ok": False, "code": "need_confirm",
                            "risk": {"level": lv, "label": lb, "items": items},
                            "msg": "「%s」不是应用自带的安装包，跑起来会改动系统：%s"
                                   % (nm, "、".join(items[:3]) or lb)})
                return
            # 网页显式提权（0.0.7.42）：脚本没声明 root=1 时本来要降权，
            # 但有些外部脚本自己会检查 uid 并拒绝非 root。前端确认弹窗里
            # 用户主动勾选「以 root 运行」+ 输入 yes，才把 sudo 覆盖成 1。
            # 两个条件缺一不可：只勾不敲 yes、或只敲 yes 不勾，都不提权。
            want_root = confirmed and str(body.get("root", "")) == "yes"
            if want_root:
                sudo = 1
                # 审计日志：谁、从哪、给哪个脚本提了权（审计器自己不含 body，
                # 这里把脚本名放进 event 字段，便于事后检索）。
                _audit_event("script:web-root:" + os.path.basename(p),
                             "/api/script/start", remote, actor=session)
            job = start_job(p, builtin=builtin, remote=remote, session=session, sudo=sudo)
            s2gate.log_exec(base, os.path.basename(p), job, p,
                            sudo=int(sudo), mode=("web-root" if want_root else "service"))
            self._json({"ok": True, "job": job, "name": os.path.basename(p),
                        "gate": {"code": code, "detail": detail,
                                 "mode": ("web-root" if want_root else
                                          "builtin" if builtin else "service"),
                                 "builtin": builtin}})

        elif path == "/api/script/write":
            # 把网页输入注入到脚本 pty 的 stdin（应答脚本里的 read / y-n）
            job = str(body.get("job", ""))
            data = str(body.get("data", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                fd = info["fd"] if info else None
            if fd is None:
                self._json({"ok": False, "msg": "当前没有等待输入的脚本"}, 409)
                return
            try:
                os.write(fd, data.encode("utf-8"))
            except OSError as e:
                self._json({"ok": False, "msg": "写入失败：%s" % e})
                return
            self._json({"ok": True})

        elif path == "/api/script/kill":
            # 强制结束当前脚本；任务来源仍由 job ID 与会话绑定校验。
            job = str(body.get("job", ""))
            with JOB_LOCK:
                info = JOBS.get(job)
                pid = info["pid"] if info else None
                if info:
                    info["killed"] = True
            if pid is None:
                self._json({"ok": False, "msg": "会话不存在"})
                return
            try:
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            except Exception:
                try:
                    os.kill(pid, signal.SIGKILL)
                except Exception:
                    pass
            self._json({"ok": True, "msg": "已发送终止信号"})

        elif path == "/api/script/publish":
            # 把隔离区（scratch/）里的脚本"发布"到顶层，发布后才进列表
            nm = os.path.basename(str(body.get("name", ""))).replace("..", "")
            base = script_target_dir()
            src = os.path.join(base, s2gate.SCRATCH, nm)
            if not os.path.isfile(src):
                self._json({"ok": False, "msg": "隔离区里没有 %s" % nm})
                return
            with s2gate.UPLOAD_LOCK:
                ok, code, detail, _sudo = s2gate.check_file(src, base)
                if not ok:
                    self._json({"ok": False, "code": code,
                                "msg": "脚本网关拦截：%s" % detail})
                    return
                os.replace(src, os.path.join(base, nm))
            self._json({"ok": True, "msg": "已发布 %s（%s）" % (nm, detail),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/script/delete":
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            # 随包固化脚本（00/10/20、自愈包、SATA/USB 安装包）不可删除：
            # 服务端兜底拒绝，防止绕过前端禁用的删除按钮。
            if _is_pinned_script(name):
                code = "builtin" if name in BUILTIN_SCRIPT_NAMES else "pinned"
                msg = ("内置脚本不可删除（只允许删外置脚本）" if code == "builtin"
                       else "随包内置脚本不可删除（随包自带）")
                self._json({"ok": False, "code": code, "msg": msg}, 403)
                return
            p = script_by_name(name)
            if not p:
                self._json({"ok": False, "msg": "脚本不存在"})
                return
            # 只看名单：随应用发的 7 个一键脚本不可删，其余（包括历史遗留在内置区的）
            # 一律可删。按目录判会把这些外来脚本误锁死。
            if _is_builtin_script(p):
                self._json({"ok": False, "code": "builtin",
                            "msg": "内置脚本不可删除（只允许删外置脚本）"}, 403)
                return
            # 已经在待安装区里的条目不能再"删"一遍 —— 那等于把文件自己搬给自己；
            # 真删只有右键「丢弃」那一条路。
            if os.path.dirname(os.path.abspath(p)) == os.path.abspath(hwctl.MOD_PENDING):
                self._json({"ok": False,
                            "msg": "它已经在待安装区：右键用「丢弃」才真删"})
                return
            # 0.0.7.42：.sh 与 .run 一律进回收站，不再 os.remove。
            # 已装模块本体在 patches.d / 卡片位，收走安装包动不到它；
            # 用户在回收站里可还原到原目录，或明确确认后彻底删除。
            ok, msg = hwctl.trash_script(p)
            self._json({"ok": ok,
                        "msg": msg if ok else "移入回收站失败：%s" % msg,
                        "items": hwctl.all_trash_items(),
                        "scripts": hwctl.list_scripts()})

        elif path in ("/api/modules/restore", "/api/modules/discard"):
            # 待安装区（.run 安装包 / 补丁模块整体）的两个手势：装回、丢弃。
            # 丢弃是唯一真删的入口，由用户明确点。
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            kind = str(body.get("kind", "module") or "module")
            if not name:
                self._json({"ok": False, "msg": "缺少 name"})
                return
            if path.endswith("restore"):
                ok, msg = hwctl.restore_pending(name, kind)
            else:
                ok, msg = hwctl.discard_pending(name)
            self._json({"ok": ok, "msg": msg, "scripts": hwctl.list_scripts()})

        elif path in ("/api/installed/list", "/api/installed/restore",
                      "/api/installed/discard", "/api/installed/restore_all",
                      "/api/installed/discard_all"):
            # 回收站：已装区历史归档 + 用户主动删掉的 .sh / .run。
            # 四个手势：单项还原、单项删除、全部还原、全部清空。删是真删，只由用户点。
            if path.endswith("/list"):
                self._json({"ok": True, "items": hwctl.all_trash_items()})
                return
            name = os.path.basename(str(body.get("name", ""))).replace("..", "")
            kind = str(body.get("kind", "") or "")
            # 老前端不带 kind：按文件所在区兜底判断，别把脚本条目当模块处理。
            if not kind and os.path.isfile(os.path.join(hwctl.SCRIPT_TRASH, name)):
                kind = "script"
            if path.endswith("restore_all"):
                ok, msg = hwctl.restore_all_installed()
            elif path.endswith("discard_all"):
                ok, msg = hwctl.discard_all_installed()
            elif path.endswith("restore"):
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = (hwctl.restore_script_trash(name) if kind == "script"
                           else hwctl.restore_installed(name))
            else:
                if not name:
                    self._json({"ok": False, "msg": "缺少 name"})
                    return
                ok, msg = (hwctl.discard_script_trash(name) if kind == "script"
                           else hwctl.discard_installed(name))
            self._json({"ok": ok, "msg": msg, "items": hwctl.all_trash_items(),
                        "scripts": hwctl.list_scripts()})

        elif path == "/api/update/check":
            # 手动检查 GitHub 最新 Release（只读，不下载）
            self._json(hwctl.update_check())

        elif path == "/api/update/install":
            # 下载最新 .fpk 并调用 appcenter-cli 后台安装（会重启应用）
            self._json(hwctl.update_install())

        elif path == "/api/restart":
            port = body.get("port")
            msg = ""
            if port not in (None, ""):
                try:
                    port_i = int(port)
                except (TypeError, ValueError):
                    self._json({"ok": False, "msg": "端口必须是数字"})
                    return
                if not 1 <= port_i <= 65535:
                    self._json({"ok": False, "msg": "端口范围必须是 1–65535"})
                    return
                r = hw_call("set_port", {"port": port_i})
                msg = r.get("msg", "")
                if not r.get("ok"):
                    self._json(r)
                    return
            cmd = os.environ.get("S2_APP_CMD", "/var/apps/wocyber_S2/cmd/main")
            subprocess.Popen(
                ["bash", "-c", "sleep 1; %s stop >/dev/null 2>&1; sleep 2; %s start >/dev/null 2>&1" % (cmd, cmd)],
                start_new_session=True)
            self._json({"ok": True, "msg": msg or "应用正在重启"})

        elif path == "/api/access/login":
            self._access_login(body)

        else:
            self._json({"ok": False, "msg": "未知接口"}, 404)


def main():
    write_pid()
    # 把实际监听端口写回环境变量，供 hwctl.collect_sensor() / collect_status() 读取
    # （否则启动脚本没显式 export PORT 时，hwctl 读到空字符串，前端显示"端口 —"）
    os.environ["PORT"] = str(PORT)
    # 启动时把桌面入口 ui/config 与「应用设置→配置」表单的端口初始值对齐到
    # settings.conf 的 PORT，避免升级/重装后表单默认值仍是包内的 18899。
    try:
        hwctl.sync_port_files(PORT)
    except Exception as e:
        sys.stderr.write("端口配置同步跳过：%r\n" % (e,))
        sys.stderr.flush()
    # 首次启用 / 新装：只补「还不存在」的配置为系统原生默认；升级或已有配置一个字节不动。
    # 放在起监听之前，保证首屏读到的就是原生默认。
    try:
        created = hwctl.ensure_native_defaults()
        if created:
            sys.stderr.write("已写入原生默认配置：%s\n" % " ".join(created))
            sys.stderr.flush()
    except Exception as e:
        sys.stderr.write("原生默认初始化跳过：%r\n" % (e,))
        sys.stderr.flush()
    # 预热网络/磁盘速率基线：io_rates 首帧只建基线返回 None，前端首帧
    # /api/sensor 与 /api/state 又会连着命中 0.5s 最小间隔，导致这两块读数
    # 首屏空 2 秒。原先在监听前同步采两次（warmup_io_rates 内含 0.58s sleep），
    # 真机上让「启动」命令白白多等 0.58s；改到后台线程，监听立即建立。
    # 登录页阶段还有 _warm_login_snapshot 会再采一轮，基线照样填得上。
    def _warm_io_async():
        try:
            hwctl.warmup_io_rates()
            sys.stderr.write("IO 速率基线已预热\n")
            sys.stderr.flush()
        except Exception as e:
            sys.stderr.write("IO 速率预热跳过：%r\n" % (e,))
            sys.stderr.flush()
    threading.Thread(target=_warm_io_async, daemon=True).start()
    # 没有访问口令时只监听本机：口令是唯一挡住局域网调用 root 脚本的东西，
    # 缺失时必须 fail-closed（本机可用、局域网不可达），不能静默 0.0.0.0 放行。
    bind_host = "0.0.0.0" if ACCESS_TOKEN else "127.0.0.1"
    srv = BoundedHTTPServer((bind_host, PORT), Handler)
    sys.stderr.write("S2 硬件控制台 监听 %s:%d (root=%s) 网页访问口令保护=%s\n"
                     % (bind_host, PORT, hwctl.is_root(), bool(ACCESS_TOKEN)))
    # 只监听当前配置的一个端口；改端口后旧端口不再自动兼容监听。
    # 用户口径：不想长期占用 18899，也不希望改端口后仍有两个入口。
    if not ACCESS_TOKEN:
        sys.stderr.write("警告：未设置访问口令，已限制为仅本机访问（127.0.0.1）。"
                         "请在应用设置里重新设置口令后重启。\n")
    sys.stderr.flush()
    # 登录页 gzip 预热：桌面页内联 three.js 约 1MB，A55 上 gzip(level 6) 要
    # 150~350ms。_gzip_login_html 已用 lru_cache 缓存，但只有第一个真实用户
    # 才触发压缩、被迫等这几百毫秒。监听建立后后台自己请求两种登录页，把
    # 压缩结果提前填进缓存，首个用户直接命中。失败不影响功能（退化为按需压缩）。
    def _warm_login_gzip():
        try:
            time.sleep(0.1)  # 等 serve_forever 真正开始接受连接
            for path in ("/login", "/login?mobile=1"):
                try:
                    req = urllib.request.Request(
                        "http://127.0.0.1:%d%s" % (PORT, path),
                        headers={"Accept-Encoding": "gzip"})
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        resp.read()
                except Exception:
                    pass
        except Exception:
            pass
    threading.Thread(target=_warm_login_gzip, daemon=True, name="s2-gzip-warm").start()
    # 静态资源 gzip 后台预热：不阻塞监听；请求未命中时 _gzip_static_for 会现场兜底。
    threading.Thread(target=_warm_static_gzip, daemon=True, name="s2-static-gzip").start()
    # 升级收尾：只有存在 post-pending.json（刚升级完）时才起线程；由新装代码执行
    # 回调同步 / 清单对齐 / 卡片对齐，单步失败只记日志，不影响服务启动。
    def _s2post_async():
        try:
            s2post.run_pending()
        except Exception as e:  # noqa: BLE001
            sys.stderr.write("升级收尾异常（忽略）：%r\n" % (e,))
            sys.stderr.flush()
    try:
        if os.path.isfile(os.path.join(hwctl.UPDATE_DIR, hwctl.UPDATE_POST_PENDING_NAME)):
            threading.Thread(target=_s2post_async, daemon=True, name="s2-post").start()
    except Exception:
        pass
    srv.serve_forever()


if __name__ == "__main__":
    main()
