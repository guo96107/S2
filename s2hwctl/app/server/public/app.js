/* S2 硬件控制台 前端逻辑 */
/* ---- unslop v2.3 统一线性图标集：16px / 1.5 描边 / currentColor ---- */
var S2_ICONS = {
  package:'<path d="M3 7.5 12 3l9 4.5v9L12 21l-9-4.5z"/><path d="M3 7.5 12 12l9-4.5M12 12v9"/>',
  gear:'<circle cx="12" cy="12" r="3"/><path d="M12 2.6v2.2M12 19.2v2.2M4.4 4.4l1.6 1.6M18 18l1.6 1.6M2.6 12h2.2M19.2 12h2.2M4.4 19.6 6 18M18 6l1.6-1.6"/>',
  module:'<rect x="3" y="5" width="18" height="14" rx="2"/><path d="M3 10h18M8 5v5"/>',
  file:'<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4M9 12h6M9 16h6"/>',
  trash:'<path d="M4 7h16M9 7V4h6v3M6 7l1 14h10l1-14M10 11v6M14 11v6"/>',
  restore:'<path d="M4 12a8 8 0 1 0 3-6.2M4 4v4h4"/>',
  eye:'<path d="M2.5 12S6 6 12 6s9.5 6 9.5 6-3.5 6-9.5 6-9.5-6-9.5-6z"/><circle cx="12" cy="12" r="2.5"/>',
  edit:'<path d="M4 20h4L19 9l-4-4L4 16zM14 6l4 4"/>',
  up:'<path d="M12 19V5M6 11l6-6 6 6"/>',
  check:'<path d="M4 12.5 9 17l11-11"/>',
  cross:'<path d="M6 6l12 12M18 6 6 18"/>',
  bolt:'<path d="M13 2 5 14h6l-1 8 8-12h-6z"/>',
  sound:'<path d="M4 9v6h4l5 4V5L8 9zM17 8a5 5 0 0 1 0 8"/>',
  search:'<circle cx="11" cy="11" r="7"/><path d="M16 16l5 5"/>',
  view:'<path d="M3 5h18v14H3zM3 9h18"/>'
};
function UIcon(name, size){
  var p = S2_ICONS[name] || S2_ICONS.file;
  var z = size || 16;
  return '<svg class="ui-ic" width="'+z+'" height="'+z+'" viewBox="0 0 24 24" fill="none" '
       + 'stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" '
       + 'aria-hidden="true">'+p+'</svg>';
}
/* 安全设置「图标 + 文本」：图标走 SVG，文本走 textContent，杜绝注入 */
function setIconText(el, icon, text){
  el.innerHTML = UIcon(icon);
  el.appendChild(document.createTextNode(' ' + text));
}
const $ = (s) => document.querySelector(s);
const state = { conf: null, leds: [] };
var S2_LAST_SENSOR = {};  /* 最近一帧 /api/sensor，风扇温控卡复用 */
const NEST = { cpu: 2 * Math.PI * 86, hdd: 2 * Math.PI * 66, fan: 2 * Math.PI * 46 };  // 同心环嵌套仪表盘各环周长          // r=48 的圆周长
/* 趋势图（对齐 fnOS-S2hwd 仓库）：固定 121 点，按真实时间轴绘制。 */
const N = 121;
const TREND = [];               // [{t, cpu, hdd, fan}, …] 按 t 升序，最旧在前
const PAD = { l: 38, r: 46, t: 12, b: 22 };
/* 采样周期固定 2 秒，与 refresh 的调度周期一致；保留函数形态供窗口计算读取。 */
function loadPollSec() {
  // 0.0.2.9 修复：本版本真实采样周期由 setInterval(refresh, 2000) 决定，
  // 是 2 秒而非 1 秒。pollSec 必须与之一致，否则 chartWindow 按 1 秒算 120s
  // 窗口，而 121 个点实际跨 242s，导致曲线只画一半、时间轴标注也错。
  return 2;
}
let pollSec = loadPollSec();
let lastSampleAt = 0;
let trendFrom = null;
let trendDirty = false;
let interactLock = false;  // 编辑配置时锁住 refreshFull 不覆盖正在改的值
const DEFAULT_BEEP_MS = 130;  // 蜂鸣器默认鸣叫时长，与 hwctl.py / 20-开关机声光特效.sh / CLI 同源
let savedBeepMs = DEFAULT_BEEP_MS;  // 设备上已保存的鸣叫时长（滑块松手即保存，失败时回滚）
let lastSensorOkAt = 0;
let sensorUnavailable = false;
function lockConfig() { interactLock = true; }
function unlockConfig() { interactLock = false; }
/* 对齐仓库：禁用浏览器刷新时的滚动恢复。
   浏览器默认会在刷新后把页面滚回上次位置，但那一刻 DOM 还是空壳、内容高度没撑开
   （body 只有约 1441px，正常 4286px），于是「先跳到旧滚动位 → 内容撑开又回落」
   形成肉眼可见的上下抖动。交给本页自己管滚动：刷新一律从顶部渲染，不再闪。 */
if ('scrollRestoration' in history) history.scrollRestoration = 'manual';

/* ============================================================
   0.0.7.7 统一操作反馈层
   ------------------------------------------------------------
   旧版每个按钮各写各的反馈：多数按钮按下后自身没有任何处理中状态、可以连点；
   "正在…"提示 15ms 后就被结果覆盖（一闪）；部分提示在结果回来之前就宣布成功。
   这里统一成三层，所有经 api() 发出的写操作自动获得：
     ① 按下即反馈（0ms）：被点的控件（分段按钮按整组、开关按整行）立刻进入
        fb-busy：微光扫过 + aria-busy，期间再点会被吞掉并轻晃一下，杜绝连点竞态；
     ② 结果即反馈：请求返回瞬间控件闪一下绿/红描边，同时弹结果提示；
     ③ 慢操作才出"正在…"：220ms 内完成的操作不弹过渡提示（不再一闪而过），
        超过 220ms 才显示带转圈的"正在…"，结果回来再原地替换。
   提示时长按文字长度自适应，错误停留更久；点击提示可立即关闭。
   ============================================================ */
var _toastTimer = 0, _busyTimer = 0;
/* 0.0.7.44：提示排队。原来后一条会直接把前一条顶掉 —— 连点两次保存、或一次批量操作
   连着抛两条不同错误时，前一条根本来不及看。改成最多 3 条的队列顺序播：
   ① 错误优先留在队列里（队列满时先丢最早的非错误条目）；
   ② 「正在…」与它的结果仍然是原地替换，不走队列，否则过渡提示会滞后；
   ③ 队列积压超过 2 条时把当前这条的剩余时间压到 1.1s，尽快把积压播完。 */
var TOAST_MAX_Q = 3;
var _tq = [], _tShowing = null;
var TOAST_ICON = {
  ok: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 12.5l4.2 4.2L19 7"/></svg>',
  err: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5M12 16.4v.1"/></svg>',
  info: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5.5M12 7.6v.1"/></svg>',
  busy: '<span class="toast-spin" aria-hidden="true"></span>'
};
/* 后端有些成功文案带实现细节（守护进程名、配置路径、生效原理），给人看时只留第一句；
   失败文案保留完整原因，但限制长度。 */
function tidyMsg(msg, ok) {
  var s = String(msg == null ? '' : msg).replace(/\s+/g, ' ').trim();
  if (ok === false) return s.length > 140 ? s.slice(0, 138) + '…' : s;
  if (s.length > 44) {
    var cut = s.search(/[（(；;。]/);
    if (cut >= 6) s = s.slice(0, cut);
  }
  return s.length > 60 ? s.slice(0, 58) + '…' : s;
}
function _toastPaint(kind, html) {
  const t = $('#toast');
  if (!t) return null;
  t.innerHTML = html;
  t.className = 'toast show ' + kind;
  /* 失败要打断读屏当前播报（assertive），成功/提醒排队播报（polite）——
     否则「保存失败」可能被读屏吞在后面。 */
  t.setAttribute('aria-live', kind === 'err' ? 'assertive' : 'polite');
  return t;
}
function _toastDur(kind, text) {
  return kind === 'err' ? Math.min(7000, 3500 + text.length * 45)
                        : Math.min(4200, 1700 + text.length * 40);
}
function _toastHide() {
  const t = $('#toast');
  if (t) t.className = 'toast';
  _tShowing = null;
  if (_toastTimer) { clearTimeout(_toastTimer); _toastTimer = 0; }
}
function _toastShow(kind, text) {
  const t = _toastPaint(kind, TOAST_ICON[kind] + '<span class="toast-txt"></span>');
  if (!t) return;
  t.querySelector('.toast-txt').textContent = text;
  _tShowing = { kind: kind, text: text };
  if (_toastTimer) clearTimeout(_toastTimer);
  _toastTimer = setTimeout(_toastNext, _toastDur(kind, text));
}
/* 当前这条收尾后接着播下一条，而不是被后一条顶掉 */
function _toastNext() {
  _toastTimer = 0;
  _toastHide();
  const nx = _tq.shift();
  if (nx) _toastShow(nx.kind, nx.text);
}
function toast(msg, ok) {
  if (_busyTimer) { clearTimeout(_busyTimer); _busyTimer = 0; }
  const kind = ok === false ? 'err' : (ok === 'info' ? 'info' : 'ok');
  const text = tidyMsg(msg, ok === false ? false : true);
  if (!text) return;
  /* 同一句引导已经显示时，不重复覆盖成错误提示。 */
  if (kind === 'err' && _tShowing && _tShowing.kind === 'info' && _tShowing.text === text) return;
  /* 「正在…」的结果原地替换，过渡提示不该被排到后面去 */
  if (!_tShowing || _tShowing.kind === 'busy') { _toastShow(kind, text); return; }
  /* 同一条已经在播或已在队列里，不重复堆叠 */
  if (_tShowing.kind === kind && _tShowing.text === text) return;
  for (let i = 0; i < _tq.length; i++) {
    if (_tq[i].kind === kind && _tq[i].text === text) return;
  }
  if (_tq.length >= TOAST_MAX_Q) {
    let drop = -1;
    for (let i = 0; i < _tq.length; i++) if (_tq[i].kind !== 'err') { drop = i; break; }
    _tq.splice(drop < 0 ? 0 : drop, 1);
  }
  _tq.push({ kind: kind, text: text });
  /* 积压了就加速消化当前这条，别让用户等一串 4 秒 */
  if (_tq.length > 1 && _toastTimer) {
    clearTimeout(_toastTimer);
    _toastTimer = setTimeout(_toastNext, 1100);
  }
}
function toastBusy(msg) {
  if (_busyTimer) clearTimeout(_busyTimer);
  const text = msg || '正在处理…';
  _busyTimer = setTimeout(function () {
    _busyTimer = 0;
    const t = _toastPaint('busy', TOAST_ICON.busy + '<span class="toast-txt"></span>');
    if (!t) return;
    t.querySelector('.toast-txt').textContent = text;
    _tShowing = { kind: 'busy', text: text };
    if (_toastTimer) clearTimeout(_toastTimer);
    /* 兜底：后端长时间无响应时 20s 后收起，不让过渡提示常驻 */
    _toastTimer = setTimeout(_toastNext, 20000);
  }, 220);
}
document.addEventListener('click', function (e) {
  const t = e.target && e.target.closest && e.target.closest('#toast');
  if (t && t.classList.contains('show')) _toastNext();
});

/* ============================================================
   0.0.7.44 应用内确认对话框
   ------------------------------------------------------------
   原来 10 处 confirm() 是原生弹窗：在嵌入式浏览器里顶着「127.0.0.1:18899 显示」的
   标题，字体、圆角、配色全和应用无关，而且不可定制按钮文案、不可键盘操作。
   这里用同一套 modal 语言重做，Promise 化以便 `if (!(await askConfirm(...))) return;`
   写法不打断原有流程；危险操作焦点默认落在「取消」，回车不会误删。
   ============================================================ */
var _askState = null;
var ASK_ICON = {
  warn: '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M10.3 3.9 2.6 17.2A1.9 1.9 0 0 0 4.3 20h15.4a1.9 1.9 0 0 0 1.7-2.8L13.7 3.9a1.9 1.9 0 0 0-3.4 0Z"/><path d="M12 8.6v5.2M12 17v.1"/></svg>',
  ask: '<svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v5.5M12 7.6v.1"/></svg>'
};
function askConfirm(body, opts) {
  const el = $('#ask');
  /* 兜底：结构缺失（旧包/裁剪版）时退回原生，功能不丢 */
  if (!el) return Promise.resolve(window.confirm(body));
  if (_askState) _askState.close(false);   /* 只允许一个，前一个按取消收尾，Promise 不会悬空 */
  const o = opts || {};
  const danger = !!o.danger;
  const title = o.title || (danger ? '确认删除' : '确认操作');
  const okBtn = $('#ask-ok'), cancelBtn = $('#ask-cancel'), ic = $('#ask-ic');
  $('#ask-title').textContent = title;
  $('#ask-body').textContent = String(body == null ? '' : body);
  okBtn.textContent = o.ok || '确定';
  cancelBtn.textContent = o.cancel || '取消';
  okBtn.className = 'btn ' + (danger ? 'danger-solid' : 'primary');
  ic.className = 'ask-ic' + (danger ? ' danger' : '');
  ic.innerHTML = danger ? ASK_ICON.warn : ASK_ICON.ask;

  return new Promise(function (resolve) {
    const prev = document.activeElement;
    function close(val) {
      if (_askState === null) return;
      _askState = null;
      el.classList.remove('open');
      el.setAttribute('aria-hidden', 'true');
      document.removeEventListener('keydown', onKey, true);
      okBtn.onclick = cancelBtn.onclick = el.onclick = null;
      /* 焦点还给触发它的按钮，键盘用户不丢位置 */
      if (prev && prev.focus && prev.isConnected) { try { prev.focus(); } catch (e) {} }
      resolve(val);
    }
    function onKey(e) {
      if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); close(false); return; }
      /* 焦点圈在两颗按钮之间，不跑到背后的页面里去 */
      if (e.key === 'Tab') {
        e.preventDefault();
        e.stopPropagation();
        (document.activeElement === okBtn ? cancelBtn : okBtn).focus();
      }
    }
    _askState = { close: close };
    okBtn.onclick = function () { close(true); };
    cancelBtn.onclick = function () { close(false); };
    el.onclick = function (e) { if (e.target === el) close(false); };
    document.addEventListener('keydown', onKey, true);
    el.classList.add('open');
    el.setAttribute('aria-hidden', 'false');
    /* 危险操作默认停在「取消」：误按回车不会删东西 */
    setTimeout(function () { try { (danger ? cancelBtn : okBtn).focus(); } catch (e) {} }, 30);
  });
}

/* ---- 控件级反馈：fb-busy / fb-ok / fb-err ---- */
var FB_ACTOR_SEL = 'button, [role="button"], input[type="checkbox"], select, input[type="time"], input[type="file"], .trash-item, .cmdk-list li';
var FB = { actor: null, at: 0 };
function fbHost(el) {
  if (!el || !el.closest) return null;
  if (el.matches('input[type="checkbox"]')) return el.closest('label') || el;
  if (el.matches('input[type="file"]')) return document.getElementById('drop') || el;
  if (el.matches('select')) {
    return document.querySelector('.ovr-seg[data-for="' + el.id + '"]') || el;
  }
  return el.closest('.seg, .ovr-seg') || el;
}
function fbMark(el) { FB.actor = el; FB.at = performance.now(); }
document.addEventListener('pointerdown', function (e) {
  const a = e.target && e.target.closest && e.target.closest(FB_ACTOR_SEL);
  if (a) fbMark(a);
}, true);
document.addEventListener('keydown', function (e) {
  if (e.key !== 'Enter' && e.key !== ' ') return;
  const a = document.activeElement;
  if (a && a.matches && a.matches(FB_ACTOR_SEL)) fbMark(a);
}, true);
document.addEventListener('change', function (e) {
  const a = e.target;
  if (a && a.matches && a.matches('input[type="checkbox"], select, input[type="time"], input[type="file"]')) fbMark(a);
}, true);
/* 防连点：处理中的控件（分段按整组）吞掉新的点击，并轻晃一下告诉用户"还在处理" */
document.addEventListener('click', function (e) {
  const a = e.target && e.target.closest && e.target.closest(FB_ACTOR_SEL);
  if (!a) return;
  const h = fbHost(a);
  if (h && h.classList.contains('fb-busy')) {
    e.preventDefault();
    e.stopImmediatePropagation();
    h.classList.remove('fb-nudge'); void h.offsetWidth; h.classList.add('fb-nudge');
  }
}, true);
/* 写操作开始：把最近一次交互的控件置为处理中（2.5s 内的交互才算，后台轮询不受影响） */
function fbBegin() {
  const a = FB.actor;
  if (!a || !a.isConnected || performance.now() - FB.at > 2500) return null;
  const h = fbHost(a);
  if (!h) return null;
  h._fbN = (h._fbN || 0) + 1;
  h.classList.remove('fb-ok', 'fb-err');
  h.classList.add('fb-busy');
  h.setAttribute('aria-busy', 'true');
  return h;
}
function fbEnd(h, ok) {
  if (!h) return;
  h._fbN = Math.max(0, (h._fbN || 1) - 1);
  if (h._fbN) return;
  h.classList.remove('fb-busy');
  h.removeAttribute('aria-busy');
  if (ok === undefined || ok === null) return;
  void h.offsetWidth;
  h.classList.add(ok ? 'fb-ok' : 'fb-err');
  clearTimeout(h._fbT);
  h._fbT = setTimeout(function () { h.classList.remove('fb-ok', 'fb-err'); }, ok ? 700 : 1400);
}
/* 未经 api() 的操作（上传走原始 fetch、纯前端动作）手动套用同一套反馈 */
async function fbRun(el, fn) {
  if (el) fbMark(el);
  const h = fbBegin();
  let ok;
  try { const r = await fn(); ok = !(r && r.ok === false); return r; }
  catch (e) { ok = false; throw e; }
  finally { fbEnd(h, ok); }
}
/* op → 即时提示文案；未列的操作用通用文案。 */
var HW_BUSY_MSG = {
  beep_test: '正在试听…',
  set_beep: '正在保存蜂鸣器设置…',
  set_led_override: '正在切换灯光…',
  recommend: '正在应用推荐设置…',
  restore_all: '正在恢复系统默认设置…',
  set_power_schedule: '正在保存定时开关机…',
  set_fan: '正在保存风扇设置…',
  service: '正在处理服务…',
  patch: '正在处理模块…'
};

/* ---------- 控制台请求 ---------- */
try { localStorage.removeItem('s2token'); } catch (e) {}
async function api(path, body) {
  const opt = { headers: {} };
  if (body) { opt.method='POST'; opt.headers['Content-Type']='application/json'; opt.headers['X-S2-Request']='1'; opt.body=JSON.stringify(body); }
  const fbh = (body || /^\/api\/script\/get/.test(path)) ? fbBegin() : null;
  let r, data={}, timer = 0, ctl = null;
  /* 弱网/半开连接下 fetch 可能长期悬挂：加超时，避免轮询 busy 标记永久卡住。
     超时按路径分级，必须大于后端最长耗时：update/check 走 GitHub（后端 15s）、
     /api/hw 经硬件代理（后端 15s），若前端先 abort 会把正常的慢响应误报成设备故障。
     普通状态轮询仍用 10s。 */
  const timeoutMs = /^\/api\/update(?:\/|\?|$)/.test(path) || /^\/api\/hw(?:\?|$)/.test(path)
    ? 25000 : 10000;
  if (typeof AbortController !== 'undefined') {
    ctl = new AbortController();
    opt.signal = ctl.signal;
    timer = setTimeout(function () { try { ctl.abort(); } catch (e) {} }, timeoutMs);
  }
  try { r=await fetch(path,opt); try { data=await r.json(); } catch(e) { data={}; } }
  catch(e) {
    fbEnd(fbh,false);
    if (e && e.name === 'AbortError') return {ok:false,code:'timeout',msg:'请求超时，请检查设备连接'};
    return {ok:false,code:'network',msg:'连不上设备：'+((e&&e.message)||'网络错误')};
  }
  finally { if (timer) clearTimeout(timer); }
  if (data && data.access_required) { location.replace('/login'); return {ok:false,code:'access_required',msg:data.msg||'请先输入控制台访问口令'}; }
  fbEnd(fbh,data&&data.ok!==false&&r.ok);
  /* 同源桌面/手机标签共用设备端配置；写入成功后通知其他打开的页面回读权威状态。 */
  if (body && data && data.ok !== false && r.ok && /^\/api\/(?:hw|config|installed|modules|script\/save)/.test(path)) {
    announceConfigChange();
  }
  return data;
}

/* 多标签配置同步：不传配置内容，只发失效通知；接收方从设备 API 回读，避免本地副本分叉。 */
window.S2ConfigSync = ('BroadcastChannel' in window) ? new BroadcastChannel('s2-config-sync') : null;
function announceConfigChange() {
  try { if (window.S2ConfigSync) window.S2ConfigSync.postMessage({ type: 'changed' }); } catch (e) {}
  /* 旧版 WebView 没有 BroadcastChannel 时，用同源 storage 事件作轻量兜底。 */
  if (!window.S2ConfigSync) {
    try { localStorage.setItem('s2-config-sync', String(Date.now())); } catch (e) {}
  }
}
if (window.S2ConfigSync) {
  window.S2ConfigSync.onmessage = function (event) {
    if (event && event.data && event.data.type === 'changed' && !document.hidden) refreshFull();
  };
}
window.addEventListener('storage', function (event) {
  if (event.key === 's2-config-sync' && !document.hidden) refreshFull();
});
/* 单一秒级节拍：运行时长、顶栏时钟、定时关机倒数共用一个 setInterval；
   页面隐藏时整体暂停，回到前台立即补一拍，避免后台空转。 */
var S2TickHub = (function () {
  var subs = [], timer = 0;
  function tick() {
    for (var i = 0; i < subs.length; i++) {
      try { subs[i](); } catch (e) { if (window.console) console.warn('[S2TickHub]', e); }
    }
  }
  function start() {
    if (timer || document.hidden) return;
    tick();
    timer = setInterval(tick, 1000);
  }
  function stop() {
    if (timer) { clearInterval(timer); timer = 0; }
  }
  document.addEventListener('visibilitychange', function () {
    if (document.hidden) stop(); else start();
  });
  return {
    add: function (fn) {
      if (typeof fn !== 'function') return function () {};
      subs.push(fn);
      if (!document.hidden) start();
      return function () { var i = subs.indexOf(fn); if (i >= 0) subs.splice(i, 1); };
    },
    start: start,
    stop: stop
  };
})();

/* 0.0.7.7：成功提示由前端按"刚才请求了什么"生成，短而准；后端文案只在失败、
   或后端返回了需要用户知道的附加情况时才用（例如定时开机未生效、模块未通过校验）。 */
var LED_CN = {
  power: { restore: '系统', auto: '自动（按网线亮灯）', off: '关灯' },
  sata: { restore: '系统', orange: '休眠时亮橙色', off: '关灯' }
};
function hwOkMsg(op, p, r) {
  p = p || {};
  switch (op) {
    case 'set_led_override':
      if (p.power) return '电源灯：' + (LED_CN.power[p.power] || p.power);
      if (p.sata) return '硬盘灯：' + (LED_CN.sata[p.sata] || p.sata);
      return '灯光已切换';
    case 'beep_test': return '已鸣叫 ' + (p.ms || '') + ' ms';
    case 'set_beep':
      return '已保存：开关机提示音' + (Number(p.enable) ? '开' : '关') + '，时长 ' + p.ms + ' ms';
    case 'recommend': return '已应用推荐设置';
    case 'restore_all': return '已全部恢复为系统默认';
    default: return r && r.msg ? r.msg : '完成';
  }
}

async function hw(op, params, quiet) {
  /* 按下瞬间的控件反馈由 api() 里的统一反馈层负责（fb-busy），这里只管文字提示 */
  if (!quiet) toastBusy(HW_BUSY_MSG[op] || '正在处理…');
  const r = await api('/api/hw', { op, params }, );
  if (!quiet) {
    if (r && r.ok) toast(hwOkMsg(op, params, r), true);
    else toast((r && r.msg) || '操作失败，请重试', false);
  }
  return r || { ok: false, msg: '操作失败，请重试' };
}

/* ---------- 同心环嵌套仪表盘 ---------- */
function setRing(id, val, max, warn, crit) {
  const el = document.querySelector('.ng-prog.ng-' + id);
  if (!el) return;
  const C = NEST[id];
  const n = parseFloat(val);
  el.style.strokeDasharray = C.toFixed(1);
  el.classList.remove('warn', 'crit');
  if (isNaN(n)) { el.style.strokeDashoffset = C; return; }
  const p = Math.max(0, Math.min(1, n / max));
  el.style.strokeDashoffset = (C * (1 - p)).toFixed(1);
  if (crit && n >= crit) el.classList.add('crit');
  else if (warn && n >= warn) el.classList.add('warn');
}

/* ---------- 四枚 220° 指针仪表（对齐 fnOS-S2hwd 仓库 / JK 监控台） ----------
   0 在左下、满量程在右下；分段色带 + 刻度 + 告警/临界外圈；锥形指针用 CSS
   transform 旋转，过渡交给 CSS（--dur）。整段自包含，避免与 wocyber 旧代码冲突。 */
var GZ = { A0: 200, SW: 220, C: 80, CY: 70, R: 58 };
var REDUCE_MOTION = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
function gNum(v) { var n = parseFloat(v); return isFinite(n) ? n : null; }
function gHas(v) { return v !== null && v !== undefined && !(typeof v === 'number' && isNaN(v)); }
function gClamp(v, a, b) { return Math.max(a, Math.min(b, v)); }
function gLv(v, w, c) { if (!gHas(v)) return ''; if (!gHas(w) || !gHas(c)) return 'ok'; return v >= c ? 'crit' : v >= w ? 'warn' : 'ok'; }
/* 档位判定：与「风扇温控」卡同一口径 —— <60 绿 / 60–89 橙 / >=90 红。
   0.0.7.42：去掉 zeroNa（0% 落 na 变灰）—— 风扇停在 0% 时整块表盘连指针、
   外圈都灰掉，看着像没数据；0% 是一个正常读数，按「正常档」画满即可。 */
function gLevel(v, g) {
  if (!gHas(v)) return 'na';
  return gLv(v, g.warn, g.crit) || 'ok';
}
function gEsc(s) { return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) { return ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'})[c]; }); }
function gPt(a, r) { a = a * Math.PI / 180; return [GZ.C + r * Math.cos(a), GZ.CY - r * Math.sin(a)]; }
function gAng(x, max) { return GZ.A0 - GZ.SW * gClamp(x / max, 0, 1); }
function gArc(x0, x1, max, r) {
  var a0 = gAng(x0, max), a1 = gAng(x1, max), p = gPt(a0, r), q = gPt(a1, r);
  return 'M' + p[0].toFixed(2) + ' ' + p[1].toFixed(2) + 'A' + r + ' ' + r + ' 0 ' + (a0 - a1 > 180 ? 1 : 0) + ' 1 ' + q[0].toFixed(2) + ' ' + q[1].toFixed(2);
}
function gLine(a, r0, r1, cls) {
  var p = gPt(a, r0), q = gPt(a, r1);
  return '<line class="' + cls + '" x1="' + p[0].toFixed(2) + '" y1="' + p[1].toFixed(2) + '" x2="' + q[0].toFixed(2) + '" y2="' + q[1].toFixed(2) + '"/>';
}
/* 主弧分段（2026-12-06，0.0.7.36）：按阈值把整条弧切成「绿 / 橙 / 红」三段。
   段是固定的（阈值来自配置），每段用 pathLength=100 的 dasharray 表示自己
   点亮了多少 —— 读数增长时依次点亮，颜色不随档位变化。
   弧负责「量程语义」，当前档位由指针 + 数字 + 外圈细带高亮一起表达。 */
function gSegs(g, max) {
  var w = gHas(g.warn) ? gClamp(g.warn, 0, max) : null;
  var c = gHas(g.crit) ? gClamp(g.crit, 0, max) : null;
  if (w === null || c === null || !(w < max)) return [[0, max]];
  var out = [];
  if (w > 0) out.push([0, w]);
  if (c > w) out.push([w, c]);
  if (c < max) out.push([c, max]);
  return out;
}
/* g: {id, label, sub, max, warn, crit, unit, v} */
function gaugeHtml(g) {
  var max = g.max || 100, step = (max % 20 === 0 && max / 20 <= 6) ? 20 : max / 5, R = GZ.R;
  var t = '', lab = '', x, i;
  for (x = 0; x <= max + 1e-6; x += step / 5) {
    var a = gAng(x, max), major = Math.abs(x / step - Math.round(x / step)) < 1e-6;
    t += gLine(a, R - 7, R + 7, major ? 'cut cut-m' : 'cut');
    if (major) { var p = gPt(a, R - 22); lab += '<text x="' + p[0].toFixed(1) + '" y="' + (p[1] + 3.5).toFixed(1) + '" text-anchor="middle">' + Math.round(x) + '</text>'; }
  }
  var segs = gSegs(g, max), arcs = '';
  for (i = 0; i < segs.length; i++) {
    /* 首帧兜底：还没画过数据时三段都是 0 长虚线，圆帽会把它们画成两颗
       圆点（warn / crit 位置），所以初始就用行内样式压成 butt ——
       CSS 里的 .gauge .arc{stroke-linecap:round} 会盖掉同名的表现属性，
       只有行内样式优先级更高。见 gPaint 里的说明。 */
    arcs += '<path class="arc arc-z' + (i + 1) + '" pathLength="100" style="stroke-linecap:butt" stroke-dasharray="0 100" d="'
      + gArc(segs[i][0], segs[i][1], max, R) + '"/>';
  }
  /* 外圈分档色带（2026-12-06，0.0.7.36）：整圈按阈值切成绿 / 橙 / 红三段。
     之前只画了 warn→crit（橙）和 crit→max（红），0→warn 一段是空的，
     看上去像「正常区间没有标识」。三段都画满，档位语义一眼可读：
       绿 = 正常，橙 = 偏高（风扇已明显加速），红 = 过热（接近降频）。
     段是静态的：阈值来自配置，不随读数变化，所以只在生成时画一次；
     当前档位的高亮由 .gauge.ok/.warn/.crit 的 class 交给 CSS 做，不写 DOM。 */
  var zone = '';
  if (gHas(g.warn) && gHas(g.crit) && g.warn < max) {
    var w = gClamp(g.warn, 0, max), c = gClamp(g.crit, 0, max);
    if (w > 0) zone += '<path class="zg" d="' + gArc(0, w, max, R + 10) + '"/>';
    if (c > w) zone += '<path class="zw" d="' + gArc(w, c, max, R + 10) + '"/>';
    if (c < max) zone += '<path class="zc" d="' + gArc(c, max, max, R + 10) + '"/>';
  }
  var a0 = GZ.A0, tip = gPt(a0, R - 9), b1 = gPt(a0 + 90, 4.6), b2 = gPt(a0 - 90, 4.6), tail = gPt(a0 + 180, 11);
  var f2 = function (v) { return v.toFixed(2); };
  var nd = 'M' + tip.map(f2).join(' ') + 'L' + b1.map(f2).join(' ') + 'L' + tail.map(f2).join(' ') + 'L' + b2.map(f2).join(' ') + 'Z';
  return '<div class="gauge na" id="' + g.id + '" data-max="' + max + '" tabindex="-1">' +
    '<svg viewBox="0 0 160 116" role="img" aria-label="' + gEsc(g.label) + '">' +
    '<path class="trk" d="' + gArc(0, max, max, R) + '"/>' +
    arcs +
    t + zone + lab +
    '<g class="ndl"><path class="needle" d="' + nd + '"/></g>' +
    '<circle class="hub" cx="' + GZ.C + '" cy="' + GZ.CY + '" r="5.4"/>' +
    '<text class="gv" x="' + GZ.C + '" y="' + (GZ.CY + 36) + '" text-anchor="middle">—</text></svg>' +
    '<div class="lb"><b>' + gEsc(g.label) + '</b><span class="mv" aria-hidden="true">—' + gEsc(g.unit || '') + '</span><small>' + gEsc(g.sub || '') + '</small></div></div>';
}
function gFmt(v, unit) { return !gHas(v) ? '—' : ((unit === '%' && v < 10) ? v.toFixed(1) : String(Math.round(v))); }
/* 档位迟滞（2026-12-06）：温度在阈值上下抖 1℃ 时，颜色不能跟着来回闪。
   只做「回落方向」的缓冲 —— 已经在高档、跌回阈值上方 HYST 以内仍留在高档；
   往上跨档是即时的（真热了必须立刻变红）。HYST 取满量程 1%（100℃ 表即 1℃）。 */
function gLevelH(el, v, g) {
  var lv = gLevel(v, g);
  var prev = el.__lvlH;
  if (prev && gHas(v) && gHas(g.warn) && gHas(g.crit)) {
    var h = Math.max(0.5, (g.max || 100) * 0.01);
    if (prev === 'crit' && lv === 'warn' && v > g.crit - h) lv = 'crit';
    else if (prev === 'warn' && lv === 'ok' && v > g.warn - h) lv = 'warn';
  }
  el.__lvlH = lv;
  return lv;
}
function gPaint(el, shown, v, g) {
  var max = g.max || 100, lvl = gLevelH(el, v, g);
  if (el.__lvl !== lvl) { el.__lvl = lvl; el.className = 'gauge ' + lvl + (el.__boot ? ' booting' : ''); }
  var f = gHas(shown) ? gClamp(shown / max, 0, 1) : 0;
  el.__ndl.style.transform = 'rotate(' + (f * GZ.SW).toFixed(2) + 'deg)';
  /* 分段点亮：每段只画到「当前值在本段内的比例」。
     shown 是动画中间值，boot 时从满量程扫下来，三段依次亮起再回落到目标值。
     0.0.7.40：未点亮的段必须把线帽改成 butt。原来统一 round，而
     stroke-dasharray="0 100" 的「零长度线段」在圆帽下仍会渲染成一个
     直径 = 线宽（9）的圆点 —— 橙段起点（warn）和红段起点（crit）因此
     各留下一颗圆点，读数再低也亮着，看着像两个告警灯。
     零长度 + butt 什么都不画；一旦点亮再换回 round，弧头仍是圆的。 */
  var segs = gSegs(g, max), i, d, cap;
  for (i = 0; i < el.__arcs.length; i++) {
    var s = segs[i], arc = el.__arcs[i], p = 0;
    if (s && s[1] > s[0]) p = gClamp((f * max - s[0]) / (s[1] - s[0]), 0, 1);
    d = p > 0 ? (p * 100).toFixed(2) + ' 100' : '0 100';
    cap = p > 0 ? 'round' : 'butt';
    if (arc.__d !== d) { arc.__d = d; arc.style.strokeDasharray = d; }
    if (arc.__cap !== cap) { arc.__cap = cap; arc.style.strokeLinecap = cap; }
  }
  var txt = gFmt(gHas(shown) ? shown : null, g.unit);
  var h = txt === '—' ? '—' : txt + '<tspan class="gu" dx="2">' + gEsc(g.unit) + '</tspan>';
  if (el.__txt !== h) { el.__txt = h; el.__gv.innerHTML = h; }
  // v1.4.88 M2：手机横向条里的数值镜像（SVG 缩到 46px 后内部读数太小，正文旁另给一份）
  if (el.__mv) { var plain = txt === '—' ? '—' : txt + (g.unit || ''); if (el.__mv.textContent !== plain) el.__mv.textContent = plain; }
}
function gBind(el) {
  el.__ndl = el.querySelector('.ndl');
  el.__arcs = [].slice.call(el.querySelectorAll('.arc'));
  el.__arc = el.__arcs[0] || null;
  el.__gv = el.querySelector('.gv');
  el.__sub = el.querySelector('.lb small');
  el.__mv = el.querySelector('.lb .mv');
}
var gaugeBootN = 0;
function gaugeSet(g) {
  var el = document.getElementById(g.id);
  if (!el) return;
  if (!el.__ndl) gBind(el);
  el.__g = g;
  if (el.__sub && el.__sub.textContent !== (g.sub || '')) { el.__sub.textContent = g.sub || ''; el.__sub.title = g.sub || ''; }
  if (REDUCE_MOTION) { gPaint(el, g.v, g.v, g); return; }
  if (el.__bootN !== gaugeBootN) { el.__bootN = gaugeBootN; gBoot(el); return; }
  if (el.__boot) return;
  var sameV = el.__paintedV === g.v || (Number.isNaN(el.__paintedV) && Number.isNaN(g.v));
  if (sameV && el.__paintedLvl === gLevel(g.v, g)) return;
  el.__paintedV = g.v; el.__paintedLvl = gLevel(g.v, g);
  gPaint(el, g.v, g.v, g);
}
function gBoot(el) {
  gBoot.n = gBoot.n || 0;
  el.__boot = true; el.classList.add('booting');
  var t0 = Date.now(), up = 750, down = 850, run = ++gBoot.n;
  el.__run = run;
  var ease = function (x) { return 1 - Math.pow(1 - x, 3); };
  /* 收尾时清掉迟滞状态：boot 动画从满量程扫下来，沿途会把 __lvlH 带到 crit，
     不清掉的话真实读数若落在阈值下方 1℃ 内会被「回落缓冲」卡在上一档。 */
  function done() { if (el.__run !== run || !el.__boot) return; el.__boot = false; el.classList.remove('booting'); el.__lvl = null; el.__lvlH = null; gPaint(el, el.__g.v, el.__g.v, el.__g); }
  function frame() {
    if (el.__run !== run || !el.__boot) return;
    var g = el.__g, max = g.max || 100, dt = Date.now() - t0, pos;
    if (dt >= up + down) { done(); return; }
    if (dt < up) pos = max * ease(dt / up);
    else { var to = gHas(g.v) ? gClamp(g.v, 0, max) : 0; pos = max + (to - max) * ease((dt - up) / down); }
    gPaint(el, pos, pos, g);
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
  setTimeout(done, up + down + 60);
}
var gbarEl = document.getElementById('gbar');
if (gbarEl) {
  gbarEl.innerHTML = [
    /* 量程 100℃（0.0.7.37 按用户要求从 120 改回 100）：RK3568 的过热 trip
       最高在 85℃ 一带，120 的量程有 35℃ 是永远走不到的空白，
       指针长期挤在左侧 2/3；改 100 后绿橙红三段占比 70/15/15，读数更好分辨。 */
    { id: 'g-cpu', label: 'CPU 温度', max: 100, warn: 70, crit: 85, unit: '℃' },
    { id: 'g-hdd', label: '硬盘温度', max: 80, warn: 50, crit: 60, unit: '℃' },
    { id: 'g-fan', label: '风扇转速', max: 100, warn: 60, crit: 90, unit: '%' },
    /* 0.0.7.35：CPU 占用紧挨在内存占用之前，两块都是「占用率」语义，
       放在同一侧便于横向比较；温度与转速仍在左侧 */
    { id: 'g-cpuu', label: 'CPU 占用', max: 100, warn: 85, crit: 95, unit: '%' },
    { id: 'g-mem', label: '内存占用', max: 100, warn: 80, crit: 92, unit: '%' },
  ].map(gaugeHtml).join('') + ioTileHtml('net') + ioTileHtml('disk');
}
/* ---------- 网络吞吐 / 磁盘读写方形读数（0.0.7.35） ----------
   仪表适合读「比例」，吞吐是绝对速率，指针只会贴着零位抖 —— 所以这两块
   照参考图做成方形读数：大数字 + 收/发（读/写）两行 + 底部一行补充说明。
   DOM 一次生成，之后只改文本，避免每 2 秒重排。 */
function ioTileHtml(kind) {
  var net = kind === 'net';
  var down = '<svg class="io-ar" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 1.5v9M2.6 7.4 6 10.8l3.4-3.4"/></svg>';
  var up = '<svg class="io-ar" viewBox="0 0 12 12" aria-hidden="true"><path d="M6 10.5v-9M2.6 4.6 6 1.2l3.4 3.4"/></svg>';
  return '<div class="io-tile" id="io-' + kind + '">'
    + '<div class="io-hd">' + (net ? '网络吞吐' : '磁盘读写') + '</div>'
    + '<div class="io-v"><b data-k="v">—</b><span class="io-u" data-k="u"></span></div>'
    + '<div class="io-rows">'
    + '<div class="io-row"><span class="io-k">' + (net ? down + '接收' : down + '读') + '</span><span class="io-n" data-k="a">—</span></div>'
    + '<div class="io-row"><span class="io-k">' + (net ? up + '发送' : up + '写') + '</span><span class="io-n" data-k="b">—</span></div>'
    + '</div>'
    + '<div class="io-ft" data-k="ft">—</div>'
    + '</div>';
}
/* 速率拆成「数字 + 单位」两段：数字要放大，单位得小一号。
   1024 进制；≥10 保留一位小数（107.6 KB/s / 11.8 KB/s），<10 保留两位
   （9.76 KB/s）—— 与参考图的有效位数一致，整数时去掉尾巴的 .0。 */
function rateParts(bps) {
  if (bps === null || bps === undefined) return null;
  var v = Number(bps);
  if (!isFinite(v) || v < 0) return null;
  if (v < 1) return ['0', 'B/s'];
  var units = ['B/s', 'KB/s', 'MB/s', 'GB/s'], i = 0;
  while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
  var s = v >= 10 ? v.toFixed(1) : v.toFixed(2);
  if (s.indexOf('.') >= 0) s = s.replace(/0+$/, '').replace(/\.$/, '');
  return [s, units[i]];
}
function rateText(bps) {
  var p = rateParts(bps);
  return p ? p[0] + ' ' + p[1] : '—';
}
function netFoot(n) {
  if (!n) return '—';
  var out = [];
  if (n.iface) {
    var name = /^wl/.test(n.iface) ? '无线' : (/^(?:en|eth)/.test(n.iface) ? '以太网' : n.iface);
    out.push(name);
  }
  var sp = gNum(n.speed);
  if (sp) out.push(sp >= 1000 ? (sp % 1000 ? (sp / 1000).toFixed(1) : sp / 1000) + ' Gb/s' : sp + ' Mb/s');
  return out.length ? out.join(' · ') : '—';
}
function diskFoot(k) {
  if (!k) return '—';
  var n = gNum(k.disks) || 0;
  if (!n) return '无磁盘';
  return n + ' 块磁盘 · 最忙 ' + (k.busy == null ? '—' : k.busy + '%');
}
function paintIoTile(el, total, a, b, foot) {
  if (!el) return;
  var main = rateParts(total);
  var vEl = el.querySelector('[data-k="v"]');
  var uEl = el.querySelector('[data-k="u"]');
  var vt = main ? main[0] : '—';
  var ut = main ? main[1] : '';
  if (vEl && vEl.textContent !== vt) vEl.textContent = vt;
  if (uEl && uEl.textContent !== ut) uEl.textContent = ut;
  var pairs = [['a', a], ['b', b], ['ft', foot]];
  for (var i = 0; i < pairs.length; i++) {
    var n = el.querySelector('[data-k="' + pairs[i][0] + '"]');
    if (n && n.textContent !== pairs[i][1]) n.textContent = pairs[i][1];
  }
}
function applyIoTiles(d) {
  if (!gbarEl || !d) return;
  var net = d.net_io || null, disk = d.disk_io || null;
  paintIoTile(document.getElementById('io-net'), net && net.total,
    rateText(net && net.rx), rateText(net && net.tx), netFoot(net));
  paintIoTile(document.getElementById('io-disk'), disk && disk.total,
    rateText(disk && disk.read), rateText(disk && disk.write), diskFoot(disk));
}
function fanSrcText(d) {
  var src = d.duty_source;
  if (src === 'curve') return '温控曲线 · 自动';
  if (src === 'manual') return '手动调速';
  if (src === 'thermal') return '系统温控接管';
  return (d.fan_mode === 'manual') ? '手动调速' : '自动调速';
}
function applyGauges(d) {
  if (!gbarEl || !d) return;
  var cpu = gNum(d.cpu_temp), hdd = gNum(d.hdd_max_temp),
      fan = gNum(d.fan_duty != null ? d.fan_duty : d.fan_level), mem = gNum(d.mem_pct);
  if (hdd !== null && hdd <= 0) hdd = null;
  var nd = diskCount(d.disks);
  gaugeSet({ id: 'g-cpu', label: 'CPU 温度', max: 100, warn: 70, crit: 85, unit: '℃', v: cpu, sub: cpu === null ? '' : '实时温度' });
  gaugeSet({ id: 'g-hdd', label: '硬盘温度', max: 80, warn: 50, crit: 60, unit: '℃', v: hdd, sub: nd > 0 ? (nd + ' 块盘') : '' });
  gaugeSet({ id: 'g-fan', label: '风扇转速', max: 100, warn: 60, crit: 90, unit: '%', v: fan, sub: fanSrcText(d) });
  var memSub = (d.mem_used != null && d.mem_total != null) ? (d.mem_used + ' / ' + d.mem_total + ' GB') : '';
  gaugeSet({ id: 'g-mem', label: '内存占用', max: 100, warn: 80, crit: 92, unit: '%', v: mem, sub: memSub });
  /* CPU 占用：数值来自 cpu.usage（与系统信息卡同源），副标题给频率与核心数 */
  var cpuUse = gNum(d.cpu && d.cpu.usage);
  var cpuBits = [];
  if (d.cpu && gNum(d.cpu.cur_mhz)) cpuBits.push(hwFreq(d.cpu.cur_mhz) + 'Hz');
  if (d.cpu && gNum(d.cpu.cores)) cpuBits.push(d.cpu.cores + ' 核');
  gaugeSet({ id: 'g-cpuu', label: 'CPU 占用', max: 100, warn: 85, crit: 95, unit: '%',
    v: cpuUse, sub: cpuBits.join(' · ') });
  applyIoTiles(d);
}
function replayGaugeBoot() {
  gaugeBootN++;
  if (!gbarEl) return;
  var els = gbarEl.querySelectorAll('.gauge');
  for (var i = 0; i < els.length; i++) if (els[i].__g) gaugeSet(els[i].__g);
}

/* ---------- 温度趋势（对齐 fnOS-S2hwd 仓库：双 Y 轴 / 阈值线 / 时间轴 / 面积填充） ---------- */
function chartHas(v) { return v !== null && v !== undefined && !(typeof v === 'number' && isNaN(v)); }
function chartNum(v) { var n = parseFloat(v); return isFinite(n) ? n : null; }
function sampleGapMs() { return pollSec * 1000 * 0.8; }
function windowSpanText(sec) {
  var totalMin = Math.round((sec * (N - 1)) / 60);
  if (totalMin >= 60 && totalMin % 60 === 0) return (totalMin / 60) + ' 小时';
  return totalMin + ' 分钟';
}
var TICK_STEPS_MIN = [1, 2, 5, 10, 15, 30, 60, 120];
function pickTickStepMs(spanMs) {
  var spanMin = spanMs / 60000;
  for (var i = 0; i < TICK_STEPS_MIN.length; i++) if (spanMin / TICK_STEPS_MIN[i] <= 6) return TICK_STEPS_MIN[i] * 60000;
  return TICK_STEPS_MIN[TICK_STEPS_MIN.length - 1] * 60000;
}
function timeTicks(winStart, winEnd, xAt, yText) {
  var stepMs = pickTickStepMs(winEnd - winStart);
  var t = Math.ceil(winStart / stepMs) * stepMs, out = '';
  for (; t <= winEnd; t += stepMs) {
    var d = new Date(t);
    var label = String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
    var x = xAt(t);
    var anchor = x < 24 ? 'start' : (winEnd - t < stepMs * 0.4 ? 'end' : 'middle');
    out += '<text class="axis" x="' + x.toFixed(1) + '" y="' + yText + '" text-anchor="' + anchor + '">' + label + '</text>';
  }
  return out;
}
/* 采样：同一份 sensor 对象只记一次，且按 pollSec 节流 */
function pushTrend(d) {
  trendDirty = false;
  if (d === trendFrom) return;
  trendFrom = d;
  var now = Date.now();
  if (now - lastSampleAt < sampleGapMs()) return;
  // 断层修复：页面后台/设备休眠会让上一拍距今很远，老点时间戳停在几小时前，
  // 窗口（满 121 点=最近 2 分钟）内只剩右下角几个新点 -> 左半段空白。
  // 检测到大断层就把已有历史点按名义间隔重铺到当前时刻之前，曲线重新铺满整幅。
  var _gap = now - lastSampleAt;
  if (lastSampleAt && _gap > Math.max(8000, pollSec * 5000) && TREND.length > 1) {
    var _n = TREND.length;
    for (var _i = 0; _i < _n; _i++) TREND[_i].t = now - (_n - _i) * pollSec * 1000;
    trendDirty = true;
  }
  lastSampleAt = now;
  TREND.push({
    t: now,
    cpu: chartNum(d.cpu_temp),
    hdd: chartNum(d.hdd_max_temp),
    fan: chartNum(d.fan_level),
  });
  if (TREND.length > N) TREND.shift();
  trendDirty = true;
  saveTrendCache();
  drawChart();
}
function chartVisible() {
  var v = document.querySelector('.view[data-view="overview"]');
  return !v || v.classList.contains('is-active');
}
/* 时间窗：采满 N 点后走仓库的固定窗口（最新点 - (N-1)×间隔）；
   未采满时收紧到实际数据跨度，首尾点精确贴合绘图区左右边界——
   曲线左端贴 Y 轴、右端贴边框，不在两端提前消失。
   clipPath 已放宽 4px，端点圆点不会被裁。 */
function chartWindow() {
  var last = TREND[TREND.length - 1].t, first = TREND[0].t;
  if (TREND.length >= N) return { start: last - (N - 1) * pollSec * 1000, end: last };
  if (last - first < 1) return { start: first, end: first + pollSec * 1000 }; // 单点最小跨度
  return { start: first, end: last };
}
var lastChartSig = '';
/* 坐标映射快照：drawChart 每帧绘制时写入，chartTip 悬浮时只读同一份。
   曲线 / 竖向参考线 / Tooltip 三者共用同一 winStart/winEnd/W/iw，
   杜绝「曲线用旧窗口、参考线用新窗口」导致的横向错位与漂移。 */
var CHART_GEO = null;
var chartCrossT = null;   // 参考线当前吸附的数据点时间戳（鼠标静止时用于随曲线重定位）
function drawChart(force) {
  var chart = document.getElementById('chart');
  var chartSvg = document.getElementById('chart-svg');
  if (!chart || !chartSvg || !chartVisible()) return;
  if (!force && !trendDirty && !chartResizePending) return;
  chartResizePending = false;
  var W = chart.clientWidth, H = Math.max(120, chart.clientHeight);
  if (!W || !H) return;
  if (!TREND.length) {
    if (lastChartSig !== 'empty') { chartSvg.setAttribute('viewBox', '0 0 ' + W + ' ' + H); chartSvg.innerHTML = ''; lastChartSig = 'empty'; }
    CHART_GEO = null;
    chartPaintLive(null);
    return;
  }
  var sig = W + 'x' + H + '@' + TREND.length + ':' + TREND[TREND.length - 1].t;
  if (!force && sig === lastChartSig) return;
  lastChartSig = sig;
  chartSvg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);

  /* v1.4.87 趋势图改造：Y 轴自适应数据范围。
     原来固定 20-100℃，当实测温度集中在 42-58℃ 时两条线被压成近乎水平、看不出波动。
     现按当前时间窗内 cpu/hdd 的实际 min/max 取一个"整数化 + 留边"的范围，
     保证阈值线 70/85 仍在视野内时纳入范围；最少跨 12℃，避免噪声被放大成过山车。 */
  // 0.0.2.9 修复：winStart/winEnd 必须先于下方所有使用它们的循环赋值。
  // 原来这两个 var 在 590 行才声明，var 提升到这里是 undefined，
  // `p.t < undefined || p.t > undefined` 恒 false → Y 轴纳入全部历史点，
  // 一个历史尖峰就把当前曲线压成平线。
  var _win = chartWindow();
  var winEnd = _win.end, winStart = _win.start;
  var tempVals = [];
  TREND.forEach(function (p) {
    if (p.t < winStart || p.t > winEnd) return;
    [p.cpu, p.hdd].forEach(function (v) { if (chartHas(v)) tempVals.push(v); });
  });
  var min, max;
  if (tempVals.length) {
    var dMin = Math.min.apply(null, tempVals), dMax = Math.max.apply(null, tempVals);
    min = Math.max(0, Math.floor((dMin - 4) / 5) * 5);
    max = Math.ceil((dMax + 4) / 5) * 5;
    // 阈值线在附近时纳入视野，让"离警戒还有多远"可见
    if (dMax > 60 && max < 90) max = Math.min(100, max + 5);
    // v1.4.88 激进方案：温度接近 60℃ 时把上界抬到 70，让 60℃ 警戒带真正有可见宽度
    if (dMax > 52 && max < 70) max = 70;
    if (max - min < 12) { var mid = (min + max) / 2; min = Math.max(0, mid - 6); max = mid + 6; }
  } else { min = 20; max = 100; }
  var iw = W - PAD.l - PAD.r, ih = H - PAD.t - PAD.b;
  // v1.4.91 数据诚实：窗口内有效温度样本 <4 时视为“稀疏采样”，
  // 2 个点拉不出可信趋势，不画满宽面积填充与 60℃ 警戒带（会误导成整幅渐变带）。
  var inWinCount = 0;
  TREND.forEach(function (p) {
    if (p.t < winStart || p.t > winEnd) return;
    if (chartHas(p.cpu) || chartHas(p.hdd)) inWinCount++;
  });
  var sparse = inWinCount < 4;
  var x = function (t) { return PAD.l + iw * ((t - winStart) / (winEnd - winStart || 1)); };
  var y = function (v) { return PAD.t + ih * (1 - (v - min) / (max - min)); };
  var yDuty = function (d) { return PAD.t + ih * (1 - d / 100); };
  // 记录本帧坐标映射，供 chartTip 复用（含 SVG content-box 相对 chart 的偏移）。
  var _sr = chartSvg.getBoundingClientRect();
  CHART_GEO = {
    W: W, iw: iw, winStart: winStart, winEnd: winEnd,
    left: _sr.left, top: _sr.top, rectW: _sr.width,
    min: min, max: max, ih: ih   // v1.4.88：供十字线在三条曲线上打点定位
  };

  // v1.4.89 现代审美：柔和渐变填充（面积从曲线色淡出、警戒带自顶部淡入），替代生硬的纯色块
  var gdefs = '<defs>' +
    '<linearGradient id="gAreaCpu" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="var(--d-cpu)" stop-opacity=".18"/><stop offset="100%" stop-color="var(--d-cpu)" stop-opacity="0"/></linearGradient>' +
    '<linearGradient id="gAreaHdd" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="var(--d-hdd)" stop-opacity=".16"/><stop offset="100%" stop-color="var(--d-hdd)" stop-opacity="0"/></linearGradient>' +
    '<linearGradient id="gWarnBand" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="var(--crit)" stop-opacity=".14"/><stop offset="100%" stop-color="var(--crit)" stop-opacity=".02"/></linearGradient>' +
    '</defs>';
  var out = gdefs;
  // v1.4.88 激进方案：60℃ 以上淡红警戒带——面积填充已在曲线里，这里补"离警戒区多远"的直观底纹。
  // 只在自适应视野真正越过 60℃ 时绘制，画在网格线之下作为背景。
  if (max > 60 && !sparse) {
    var bandTop = PAD.t, bandBottom = Math.max(PAD.t, y(60));
    if (bandBottom > bandTop) {
      out += '<rect class="warn-band" x="' + PAD.l + '" y="' + bandTop.toFixed(1) + '" width="' + iw +
        '" height="' + (bandBottom - bandTop).toFixed(1) + '" fill="url(#gWarnBand)"/>';
    }
  }
  // 网格线按自适应范围均分约 4-5 档；风扇百分比走独立右轴（见下方 v1.4.92），不与温度网格共用
  var gridStep = Math.max(1, Math.ceil((max - min) / 20)) * 5;
  for (var v = Math.ceil(min / gridStep) * gridStep; v <= max; v += gridStep) {
    out += '<line class="gridline" x1="' + PAD.l + '" x2="' + (W - PAD.r) + '" y1="' + y(v).toFixed(1) + '" y2="' + y(v).toFixed(1) + '"/>';
    out += '<text class="axis" x="' + (PAD.l - 8) + '" y="' + (y(v) + 3.5).toFixed(1) + '" text-anchor="end">' + v + '°</text>';
  }
  out += timeTicks(winStart, winEnd, x, H - 6);
  // v1.4.92 右侧风扇百分比轴：紫色 fan 线用 yDuty（0-100%）映射到整幅绘图区，
  // 此前没有刻度可读。左右两轴量纲不同（左=自适应℃，右=固定%）；只画右侧短刻度
  // 与百分比标签，绝不满宽画网格线，否则会把两套刻度误读成同一水平线。
  [0, 25, 50, 75, 100].forEach(function (d) {
    var yy = yDuty(d).toFixed(1);
    out += '<line class="ax-r-tick" x1="' + (W - PAD.r + 3) + '" x2="' + (W - PAD.r + 9) +
      '" y1="' + yy + '" y2="' + yy + '"/>';
    out += '<text class="axis ax-r" x="' + (W - PAD.r + 12) + '" y="' + (yDuty(d) + 3.5).toFixed(1) +
      '" text-anchor="start">' + d + '%</text>';
  });
  // 阈值线仅在落入自适应视野时绘制，避免画到画布外
  /* 0.0.5.1：只保留一条硬盘警戒线（50° 主警戒），移除 60° 线，自适应视野保持不变。
     CPU 70/85 暖色 + 硬盘 50 teal 冷色，保留 stroke-dasharray="4 4" 与「N° 警戒」文案供历史断言兼容。 */
  [[70, 'var(--warn)', 'CPU', '4 4'], [85, 'var(--crit)', 'CPU', '4 4'],
   [50, 'var(--d-hdd)', '硬盘', '6 3']].forEach(function (pair) {
    var v = pair[0], c = pair[1], who = pair[2] || 'CPU', dash = pair[3] || '4 4';
    if (v < min || v > max) return;
    out += '<line x1="' + PAD.l + '" x2="' + (W - PAD.r) + '" y1="' + y(v).toFixed(1) + '" y2="' + y(v).toFixed(1) +
      '" stroke="' + c + '" stroke-width="1" stroke-dasharray="' + dash + '" opacity=".5"/>';
    out += '<text class="axis" x="' + (PAD.l + 4) + '" y="' + (y(v) - 5).toFixed(1) + '" text-anchor="start" fill="' + c + '">' + who + ' ' + v + '° 警戒</text>';
  });
  var seriesOut = '';
  [['cpu', 'var(--d-cpu)', y, true], ['hdd', 'var(--d-hdd)', y, true], ['fan', 'var(--d-fan)', yDuty, false]].forEach(function (spec) {
    var key = spec[0], color = spec[1], yf = spec[2], filled = spec[3];
    // 只画时间窗内的点：历史点时间戳若按旧采样间隔铺开，老点 t < winStart 会落到
    // 左边界外（画到 Y 轴刻度区）。这里按 t 过滤，窗口外的点一律不参与连线。
    var pts = TREND.filter(function (p) { return chartHas(p[key]) && p.t >= winStart && p.t <= winEnd; });
    if (pts.length < 2) return;
    var xa = function (p) { return x(p.t); };
    var line = pts.map(function (p, i) { return (i ? 'L' : 'M') + xa(p).toFixed(1) + ' ' + yf(p[key]).toFixed(1); }).join(' ');
    if (filled && pts.length >= 2 && !sparse) {
      var area = line + ' L' + xa(pts[pts.length - 1]).toFixed(1) + ' ' + (PAD.t + ih) + ' L' + xa(pts[0]).toFixed(1) + ' ' + (PAD.t + ih) + ' Z';
      var grad = key === 'cpu' ? 'gAreaCpu' : 'gAreaHdd';
      seriesOut += '<path d="' + area + '" fill="url(#' + grad + ')"/>';
    }
    seriesOut += '<path d="' + line + '" fill="none" stroke="' + color + '" stroke-width="' + (filled ? 2 : 1.6) +
      '" stroke-linecap="round" stroke-linejoin="round"/>';
    if (sparse && filled) {
      pts.forEach(function (p) {
        seriesOut += '<circle cx="' + xa(p).toFixed(1) + '" cy="' + yf(p[key]).toFixed(1) + '" r="2.4" fill="' + color + '" opacity=".9"/>';
      });
    }
    var last = pts[pts.length - 1];
    seriesOut += '<circle cx="' + xa(last).toFixed(1) + '" cy="' + yf(last[key]).toFixed(1) + '" r="3" fill="' + color + '"/>';
    if (key === 'cpu') seriesOut += '<circle class="halo" cx="' + xa(last).toFixed(1) + '" cy="' + yf(last[key]).toFixed(1) + '" r="3.5" fill="none" stroke="' + color + '" stroke-width="1.5"/>';
  });
  // 曲线组套 clipPath 裁剪到绘图区，双保险：即使有浮点误差也不会画到坐标轴外
  var clipId = 'chart-clip';
  out += '<defs><clipPath id="' + clipId + '"><rect x="' + (PAD.l - 4) + '" y="' + (PAD.t - 4) +
    '" width="' + (iw + 8) + '" height="' + (ih + 8) + '"/></clipPath></defs>';
  out += '<g clip-path="url(#' + clipId + ')">' + seriesOut + '</g>';
  chartSvg.innerHTML = out;
  var last = TREND[TREND.length - 1];
  var cur = function (k) { return chartHas(last[k]) ? last[k] : '未知'; };
  chartSvg.setAttribute('aria-label',
    '近 ' + windowSpanText(pollSec) + '趋势。CPU 当前 ' + cur('cpu') + ' 摄氏度，硬盘当前 ' + cur('hdd') +
    ' 摄氏度，风扇转速 ' + cur('fan') + '%；左轴 ' + min + ' 到 ' + max + ' 摄氏度（自适应范围，70 度预警、85 度临界），' +
    '右侧为风扇转速百分比轴，0 到 100%。' + (sparse ? '当前采样点较少，趋势仅供参考。' : ''));
  var sub = document.getElementById('chart-sub');
  if (sub) {
    var have = TREND.length;
    var txt = have >= N
      ? '近 ' + windowSpanText(pollSec) + ' · ' + (pollSec === 1 ? '实时' : '每 ' + pollSec + ' 秒采样')
      : '已采 ' + have + ' / ' + N + ' 点 · ' + (pollSec === 1 ? '实时' : '每 ' + pollSec + ' 秒采样');
    if (sparse) txt += ' · 采样较少';
    if (sub.textContent !== txt) sub.textContent = txt;
  }
  /* 0.0.7.68：卡头读数条 = 常驻实时值（CPU / 硬盘 / 转速，带彩色圆点，右对齐）。
     原来卡头的「CPU / 硬盘 / 峰值」数值徽标和右侧线条图例已按用户要求删除；
     每个采样点重绘时由 chartPaintLive 同步刷新最新值（真·实时，非首屏快照）。 */
  chartPaintLive(last);
  // 参考线激活时，按本帧新快照把它重新定位到锁定时间点，
  // 保证鼠标静止、曲线滚动时参考线仍钉在同一数据点上，不产生视觉漂移。
  if (chartCrossT !== null) {
    var crossEl = document.getElementById('chart-cross');
    if (crossEl && crossEl.classList.contains('on')) {
      var rt = chartCrossT;
      if (rt < winStart) rt = winStart; else if (rt > winEnd) rt = winEnd;
      crossEl.style.left = (PAD.l + iw * ((rt - winStart) / (winEnd - winStart || 1))).toFixed(1) + 'px';
    }
  }
}
/* 趋势缓存：仓库原生 TREND 只在内存，刷新即从空开始（仓库无持久化）。
   这里加一层 localStorage 缓存，只存数值序列；刷新后按当前时间重新铺开，
   曲线形状保留、不再消失。存不下（隐私模式）就静默退化成仓库原生行为。 */
var TREND_CACHE_KEY = 's2-trend-cache';
var trendCacheAt = 0;
function saveTrendCache(force) {
  try {
    var now = Date.now();
    if (!force && now - trendCacheAt < 3000) return;   // 3 秒最多写一次，省 localStorage
    trendCacheAt = now;
    var arr = TREND.slice(-N).map(function (p) { return [p.cpu, p.hdd, p.fan]; });
    localStorage.setItem(TREND_CACHE_KEY, JSON.stringify({ t: now, d: arr }));
  } catch (e) {}
}
function restoreTrendCache() {
  if (TREND.length) return;                            // 已有数据（或预览预热）就不覆盖
  try {
    var raw = localStorage.getItem(TREND_CACHE_KEY);
    if (!raw) return;
    var o = JSON.parse(raw);
    if (!o || !o.d || !o.d.length) return;
    if (Date.now() - o.t > 2 * 3600 * 1000) return;    // 超过 2 小时的旧缓存不恢复
    var n = o.d.length, now = Date.now();
    for (var i = 0; i < n; i++) {
      var p = o.d[i];
      TREND.push({ t: now - (n - 1 - i) * pollSec * 1000, cpu: p[0], hdd: p[1], fan: p[2] });
    }
    lastSampleAt = now;
    trendDirty = true;
  } catch (e) {}
}
/* 预览环境专用：若页面注入了 window.__PREVIEW_SEED（历史点数组），预热时间轴，
   让图表一打开就铺满、接近真机长期运行的效果。真机/fpk 无此全局变量，不执行。 */
function seedPreviewTrend() {
  if (!window.__PREVIEW_SEED || !window.__PREVIEW_SEED.length) return;
  if (TREND.length) return;  // 缓存已恢复就不重复预热
  var now = Date.now(), n = window.__PREVIEW_SEED.length;
  for (var i = 0; i < n; i++) {
    var p = window.__PREVIEW_SEED[i];
    TREND.push({ t: now - (n - 1 - i) * pollSec * 1000, cpu: p.cpu, hdd: p.hdd, fan: p.fan });
  }
  lastSampleAt = now;
  trendDirty = true;
}
/* 十字线 + 数值浮层：pointer 事件同时支持鼠标与触屏；按真实时间找最近样本 */
function chartClamp01(v) { return Math.max(0, Math.min(1, v)); }
function chartAt(v, unit) { return chartHas(v) ? Math.round(v) + unit : '—'; }

/* 卡头读数条（0.0.7.68）：
   - 默认常驻显示实时值：彩色圆点 + CPU / 硬盘 / 转速 最新采样（右对齐），
     每次 drawChart（每个新采样点）刷新一次，保证和曲线/仪表同源同步；
   - 手机端触摸某点查看时临时切成「时间 + 该点数值」，抬手 3 秒后恢复实时值。
   原来卡头的「CPU/硬盘/峰值」徽标和右侧线条图例已删除。 */
var chartReadoutTimer = 0;
var chartLiveSig = '';
function chartLiveHtml(p) {
  return '<span><i style="background:var(--d-cpu)"></i>CPU <b>' + chartAt(p ? p.cpu : null, '°') + '</b></span>' +
    '<span><i style="background:var(--d-hdd)"></i>硬盘 <b>' + chartAt(p ? p.hdd : null, '°') + '</b></span>' +
    '<span><i style="background:var(--d-fan)"></i>转速 <b>' + chartAt(p ? p.fan : null, '%') + '</b></span>';
}
function chartPaintLive(p) {
  var el = document.getElementById('chart-readout');
  if (!el) return;
  if (chartReadoutTimer) return;          /* 点按查看激活中：别覆盖该点的历史读数 */
  var html = chartLiveHtml(p);
  if (html === chartLiveSig) return;      /* 数值没变不写 DOM，避免无谓重排 */
  chartLiveSig = html;
  el.innerHTML = html;
}
function chartCrossOff() {
  var cross = document.getElementById('chart-cross');
  if (cross) { cross.classList.remove('on'); cross.innerHTML = ''; }
  chartCrossT = null;
}
function chartRows(best) {
  var d = new Date(best.t);
  var p2 = function (n) { return String(n).padStart(2, '0'); };
  return '<div class="t">' + p2(d.getHours()) + ':' + p2(d.getMinutes()) + ':' + p2(d.getSeconds()) + '</div>' +
    '<div class="r"><i style="background:var(--d-cpu)"></i>CPU<b>' + chartAt(best.cpu, '°C') + '</b></div>' +
    '<div class="r"><i style="background:var(--d-hdd)"></i>硬盘<b>' + chartAt(best.hdd, '°C') + '</b></div>' +
    '<div class="r"><i style="background:var(--d-fan)"></i>转速<b>' + chartAt(best.fan, '%') + '</b></div>';
}
function chartReadoutOff() {
  var el = document.getElementById('chart-readout');
  if (chartReadoutTimer) { clearTimeout(chartReadoutTimer); chartReadoutTimer = 0; }
  chartCrossOff();   /* 读数消失时竖线一并消失，不留下悬空参考线。 */
  if (!el) return;
  el.classList.remove('on');
  chartLiveSig = '';
  chartPaintLive(TREND.length ? TREND[TREND.length - 1] : null);   /* 回到实时值 */
}
function chartShowReadout(best) {
  var el = document.getElementById('chart-readout');
  if (!el) return;
  var d = new Date(best.t);
  var p2 = function (n) { return String(n).padStart(2, '0'); };
  el.innerHTML =
    '<span class="k">' + p2(d.getHours()) + ':' + p2(d.getMinutes()) + ':' + p2(d.getSeconds()) + '</span>' +
    '<span><i style="background:var(--d-cpu)"></i>CPU <b>' + chartAt(best.cpu, '°') + '</b></span>' +
    '<span><i style="background:var(--d-hdd)"></i>硬盘 <b>' + chartAt(best.hdd, '°') + '</b></span>' +
    '<span><i style="background:var(--d-fan)"></i>转速 <b>' + chartAt(best.fan, '%') + '</b></span>';
  el.classList.add('on');
  if (chartReadoutTimer) clearTimeout(chartReadoutTimer);
  chartReadoutTimer = setTimeout(chartReadoutOff, 3000);
}

function chartTipOff() {
  var tip = document.getElementById('chart-tip');
  chartCrossOff();
  if (tip) tip.classList.remove('on');
}
/* 桌面提示框纯定位函数：跟随指针，右侧空间不足（PAD.r 是百分比轴保留区）时翻到指针左侧；
   竖直方向优先放指针上方避免压住当前数据点，空间不足改放下方，最终夹在绘图区内。
   left 是中心点坐标，配合 CSS 的 translateX(-50%) 使用。 */
function chartTipPos(px, py, W, tw, th, ih, padR, padT) {
  var gap = 14, pad = 6;
  var minX = pad + tw / 2, maxX = W - padR - pad - tw / 2;
  var left = px + gap + tw / 2;
  if (left > maxX) left = px - gap - tw / 2;   /* 右侧放不下，翻到指针左边 */
  left = Math.max(minX, Math.min(maxX, left));
  var top = py - gap - th;                     /* 优先放指针上方，不压住当前数据点 */
  if (top < pad) top = py + gap;
  top = Math.max(pad, Math.min(ih + padT - th - pad, top));
  return { left: left, top: top };
}
function chartTip(clientX, clientY, touchMode) {
  var chart = document.getElementById('chart');
  var cross = document.getElementById('chart-cross'), tip = document.getElementById('chart-tip');
  if (!chart || !cross || !tip || TREND.length < 2) return;
  var rect = chart.getBoundingClientRect();
  // 复用 drawChart 的坐标快照：与曲线严格同源，不再现算窗口/宽度。
  var geo = CHART_GEO;
  if (!geo) return;
  var W = geo.W, iw = geo.iw, winStart = geo.winStart, winEnd = geo.winEnd;
  var rel = chartClamp01((clientX - geo.left - PAD.l) / iw);
  var targetT = winStart + rel * (winEnd - winStart);
  var best = TREND[0], bestDiff = Math.abs(TREND[0].t - targetT);
  for (var i = 1; i < TREND.length; i++) {
    var diff = Math.abs(TREND[i].t - targetT);
    if (diff < bestDiff) { bestDiff = diff; best = TREND[i]; }
  }
  chartCrossT = best.t;
  var px = PAD.l + iw * ((best.t - winStart) / (winEnd - winStart || 1));
  cross.style.left = px + 'px'; cross.classList.add('on');
  // v1.4.88 激进方案：三条曲线上打同步圆点，十字线与读数严格对应同一采样点
  var geoY = function (v) {
    if (!chartHas(v)) return null;
    if (geo.min === undefined || geo.max === undefined) return null;
    return PAD.t + geo.ih * (1 - (v - geo.min) / (geo.max - geo.min));
  };
  var dots = [['cpu', best.cpu, 'var(--d-cpu)'], ['hdd', best.hdd, 'var(--d-hdd)'], ['fan', best.fan, 'var(--d-fan)']];
  cross.innerHTML = dots.map(function (d) {
    var yy = d[0] === 'fan' ? null : geoY(d[1]);   // fan 用转速轴，另算
    if (d[0] === 'fan' && chartHas(d[1])) {
      yy = PAD.t + geo.ih * (1 - d[1] / 100);
    }
    if (yy === null || yy === undefined) return '';
    return '<i class="xdot" style="top:' + yy.toFixed(1) + 'px;background:' + d[2] + '"></i>';
  }).join('');
  if (touchMode) {
    /* 手机：不显示跟随手指的浮层，数值写到卡头读数条，抬手后仍可读。 */
    tip.classList.remove('on');
    chartShowReadout(best);
  } else {
    /* 桌面 D 方案：提示框跟随指针；靠近右侧百分比轴时翻到指针左侧。 */
    tip.innerHTML = chartRows(best);
    var pos = chartTipPos(clientX - rect.left, clientY - rect.top, W,
                          tip.offsetWidth || 132, tip.offsetHeight || 76,
                          geo.ih, PAD.r, PAD.t);
    tip.style.left = pos.left.toFixed(1) + 'px';
    tip.style.top = pos.top.toFixed(1) + 'px';
    tip.classList.add('on');
  }
}
(function bindChartTip() {
  var chart = document.getElementById('chart');
  if (!chart) return;
  var isTouch = function (e) { return e.pointerType === 'touch'; };
  chart.addEventListener('pointermove', function (e) { chartTip(e.clientX, e.clientY, isTouch(e)); });
  chart.addEventListener('pointerdown', function (e) { chartTip(e.clientX, e.clientY, isTouch(e)); });
  // 触屏抬手后保留卡头读数；鼠标离开图表才收起浮层。
  chart.addEventListener('pointerleave', function (e) { if (!isTouch(e)) chartTipOff(); });
  chart.addEventListener('pointercancel', chartTipOff);
  chart.addEventListener('pointerup', function (e) { if (!isTouch(e)) chartTipOff(); });
  document.addEventListener('pointerdown', function (e) {
    if (e.target && e.target.closest && !e.target.closest('#chart')) chartReadoutOff();
  }, true);
})();
var chartResizePending = false;
window.addEventListener('resize', function () {
  chartResizePending = true;
  if (chartVisible()) requestAnimationFrame(function () { drawChart(true); });
});
/* 刷新后容器高度可能经历一次二次稳定（字体/CSS 异步落地），窗口 resize 监听抓不到
   元素自身尺寸的变化。对齐仓库「尺寸变了就重画」的思路补一个元素级观察，
   高度一旦落定立即强制重画，省得首帧按旧高度画完要等 2 秒采样才修正；
   老 webview 无 ResizeObserver 时静默降级，靠已有的 window resize + 采样重画兜底。 */
if (window.ResizeObserver && document.getElementById('chart')) {
  var chartRO = new ResizeObserver(function () {
    chartResizePending = true;
    if (chartVisible()) requestAnimationFrame(function () { drawChart(true); });
  });
  chartRO.observe(document.getElementById('chart'));
}

/* ---------- 状态灯泡 ---------- */
function setBulb(id, mode) {
  const el = document.getElementById(id);
  if (el) el.className = 'bulb ' + (mode || '');
}

/* 硬盘数量：S2 只有槽1= sda、槽2= sdb 两个盘位。
   s2hw-daemon 写入的 disks 形如 "sda=33 sdb=41"，老版本也可能是纯数字。
   两种口径都只认前两个槽位；sdc/sdd 等额外条目一律不计数，并硬上限 2。
   （原来按任意 "xxx=数字" 条目计数，旧快照里出现 sdc/sdd 就会误报「3 块」。） */
function diskCount(v) {
  if (typeof v === "string") {
    let n = 0;
    if (/\bsda=-?\d+/.test(v)) n++;
    if (/\bsdb=-?\d+/.test(v)) n++;
    if (n) return Math.min(2, n);
    return Math.min(2, parseInt(v, 10) || 0);
  }
  return Math.min(2, parseInt(v, 10) || 0);
}

/* ---------- 实时数据渲染（仅温度/趋势/服务/灯泡，不碰任何配置表单） ---------- */
function renderLive(d) {
  S2_LAST_SENSOR = d;
  setRing('cpu', d.cpu_temp, 100, 70, 85);
  setRing('hdd', d.hdd_max_temp, 80, 50, 60);
  setRing('fan', d.fan_level, 100, 70, 90);
  const cpuV = (d.cpu_temp === 0 || d.cpu_temp) ? +d.cpu_temp : null;
  const hddV = (d.hdd_max_temp === 0 || d.hdd_max_temp) ? +d.hdd_max_temp : null;
  const sysT = Math.max(cpuV == null ? -Infinity : cpuV, hddV == null ? -Infinity : hddV);
  $('#ng-temp').textContent = isFinite(sysT) ? sysT : '—';
  $('#ng-cpu-v').textContent = cpuV == null ? '—' : d.cpu_temp;
  $('#ng-hdd-v').textContent = hddV == null ? '—' : d.hdd_max_temp;
  $('#ng-fan-v').textContent = (d.fan_level === 0 || d.fan_level) ? d.fan_level : '—';

  /* 仓库风格：四枚 220° 指针仪表（含副标题） */
  applyGauges(d);
  renderFanCard(d);   /* 仓库风格风扇温控卡 */
  var curUrl = document.getElementById('cur-url');
  if (curUrl && d.port) curUrl.textContent = location.protocol + '//' + location.hostname + ':' + d.port + '/';
  pushTrend(d);
  const chart = $('#chart-svg');
  if (chart) chart.setAttribute('aria-label',
    '温度与转速趋势：CPU ' + d.cpu_temp + '℃，硬盘 ' + d.hdd_max_temp + '℃，风扇 ' + d.fan_level + '%');

  /* 顶部权限标记显示控制台服务身份。 */
  $('#b-uid').textContent = d.root ? '管理员模式' : '普通模式';
  $('#b-uid').className = 'pill' + (d.root ? ' okp' : ' warnp');
  $('#b-uid').title = d.root
    ? '硬件控制以管理员权限运行，能直接控制灯、风扇等硬件'
    : '以普通权限运行，硬件操作经中间件转交';

  updateServices(d.services || {});

  /* 0.0.6.4 摘要量化统一在 applySvcSum() 里按可见行统计，此处不再重复计算 */

  /* 电源灯：预览颜色跟守护上报的 led_state 走（green / red / off / restore / blink_red /
     system_indicator），只有旧守护没报状态时才退回按网口链路推断。 */
  const nl = d.net_link || {};
  const nState = $('#p-net-state');
  const povr = ((d.conf || {}).led_override || {}).power || 'restore';  /* 0.0.2.9 与后端原生默认 NATIVE_LED 一致 */
  const pstate = String(d.power_led || '');
  nState.className = 'state';
  if (povr === 'off') {
    nState.classList.add('neutral');  /* 0.0.3.0 关灯是主动正常操作，不用警告橙 */
    nState.textContent = '已关灯';
    setBulb('p-bulb', 'grey');
  } else if (povr === 'restore') {
    nState.classList.add('neutral');  /* 0.0.3.0 系统原生是正常态，不是警告 */
    nState.textContent = '已交回系统管理' + (nl.up ? '（网线通，系统给绿灯）' : '（网线断，系统给红灯）');
    setBulb('p-bulb', nl.up ? 'g' : 'r');
  } else if (pstate === 'blink_red') {
    nState.classList.add('down');
    nState.textContent = '正在关机，红灯闪';
    setBulb('p-bulb', 'rb');
  } else if (pstate === 'off') {
    nState.classList.add('neutral');  /* 0.0.3.0 灯灭是正常运行时状态 */
    nState.textContent = '这盏灯现在不亮';
    setBulb('p-bulb', 'grey');
  } else if (pstate === 'green') {
    nState.textContent = '网线已连接 → 绿灯';
    setBulb('p-bulb', 'g');
  } else if (pstate === 'red') {
    nState.classList.add('down');
    nState.textContent = '网线断开 → 红灯';
    setBulb('p-bulb', 'r');
  } else if (pstate === 'system_indicator') {
    nState.classList.add('warn');
    nState.textContent = '开关机灯由系统管理';
    setBulb('p-bulb', 'o');
  } else if (!nl.deployed) {
    nState.classList.add('warn');
    nState.textContent = '灯暂不可控，可在脚本窗口跑硬件自检';
    setBulb('p-bulb', 'grey');
  } else if (nl.up) {
    nState.textContent = '网线已连接 → 绿灯';
    setBulb('p-bulb', 'g');
  } else {
    nState.classList.add('down');
    nState.textContent = '网线断开 → 红灯';
    setBulb('p-bulb', 'r');
  }

  /* 硬盘灯：右上角两槽各一颗预览灯，颜色跟守护上报的**真实**状态走，不再按配置值猜。
     work=绿灯交内核 ata（有读写才闪）/ orange=休眠橙常亮 / dark=休眠灯灭 /
     off=强制全灭 / none=该槽无盘。没有上报（旧守护）时才退回按盘数与覆盖档推断。 */
  const dovr0 = ((d.conf || {}).led_override || {}).sata || 'restore';
  /* auto / breathe 与 restore 是同一行为，统一按 restore 画（不再有第二个「自动」档） */
  const dovr = (dovr0 === 'breathe' || dovr0 === 'auto') ? 'restore' : dovr0;
  const nDisk = diskCount(d.disks);
  const sataNow = String(d.sata_state || '').trim().split(/\s+/).filter(Boolean).slice(0, 2);
  /* 示意灯的颜色只跟「实测」走（守护在 auto / restore 档每拍只读 brightness 上报）：
     on=亮→绿 / off=灭→黑 / empty=空槽→黑 / error=掉盘或链路故障→红 / orange=休眠橙。
     原生档下绿不绿由系统实际灯决定，不再按配置猜（旧版一律灰，跟真实状态对不上）。 */
  const BULB_OF = {
    on: 'g', work: 'g', green: 'g', native: 'g',
    off: 'black', dark: 'black', none: 'black', empty: 'black',
    sleeping: 'black', standby: 'black',
    orange: 'o', amber: 'o',
    error: 'r', fail: 'r', fault: 'r',
  };
  /* 0.0.3.9：休眠橙是「有盘就亮橙」的槽位提示，不是守护瞬时 work/off 的复述。
     真机实测 sata_state='work none'（槽1有盘、槽2空槽）：槽1应橙、槽2应跟关灯一样灰。 */
  const slotHasDisk = (i) => {
    const st = sataNow[i];
    if (st) return st !== 'none' && st !== 'empty';
    /* 旧守护没有 sata_state：用盘数保守判断（两槽顺序） */
    return nDisk > i;
  };
  const slotBulb = (i) => {
    if (dovr === 'off') return 'grey';
    if (dovr === 'orange') return slotHasDisk(i) ? 'o' : 'grey';
    if (sataNow[i]) return BULB_OF[sataNow[i]] || 'grey';
    if (nDisk <= 0) return 'black';
    return 'g';
  };
  setBulb('d-bulb1', slotBulb(0));
  setBulb('d-bulb2', slotBulb(1));

  const dState = $('#d-led-state');
  dState.className = 'state';
  const slotText = sataNow.length
    ? sataNow.map((s, i) => '槽' + (i + 1) + ' ' + ({
      on: '绿灯亮', off: '熄灭', empty: '空槽', error: '故障',
      work: '绿灯闪', green: '绿灯闪', orange: '橙色（休眠）', amber: '橙色（休眠）',
      dark: '熄灭（休眠）', none: '空槽', sleeping: '熄灭（休眠）', standby: '熄灭（休眠）',
      native: '原生',
    }[s] || s)).join(' · ')
    : '';
  if (dovr === 'off') {
    dState.classList.add('neutral');  /* 0.0.3.0 关灯是主动正常操作，不用警告橙 */
    dState.textContent = '已关灯';
  } else if (dovr === 'orange') {
    /* 休眠橙是正常选项，不是警告；但也不用中性灰：与电源灯绿灯等正常态统一走默认蓝，
       两卡并排时不再一蓝一灰（0.0.3.0 曾加 neutral，0.0.7.83 起统一）。 */
    /* 0.0.3.9：文案与右上角两颗预览灯同口径——有盘橙、空槽熄灭 */
    dState.textContent = '休眠：有盘槽位亮橙，无盘槽位熄灭　当前：'
      + [0, 1].map((i) => '槽' + (i + 1) + ' ' + (slotHasDisk(i) ? '橙色（休眠）' : '熄灭')).join(' · ');
  } else if (nDisk > 0) {
    dState.textContent = '检测到硬盘，有读写时绿灯闪'
      + (slotText ? '　当前：' + slotText : '');
  } else {
    dState.textContent = '没插硬盘，灯不亮';
  }

}

/* ---------- 配置表单渲染（仅页面加载和手动操作后调用，定时刷新不碰） ---------- */
/* 「原生」标记上色：某项等于系统原生默认 → 保持原色；被用户改过 → 橙。
   上色对象 = 该项自己的控件 + 它上面那行标题（label 文字），这样不看下拉内容
   也能一眼看出「这张卡的设置被改过」。判据由后端 collect_status().native 给出，
   前端不自己猜（前后端判定必须同一套）。 */
function paintNative(n) {
  if (!n) return;
  const mark = (el, isNative) => {
    if (!el) return;
    el.classList.toggle('is-custom', !isNative);
    /* 控件上面那行标题：select / checkbox 的父 label */
    const lab = el.closest ? el.closest('label') : null;
    if (lab) lab.classList.toggle('is-custom', !isNative);
  };
  /* 0.0.3.0 灯光两项：is-custom 直接以控件当前值为准（restore/auto/breathe=原生），
     不再用后端 native.power_led/sata_led。原因：状态框"已关灯"取自配置值 dovr/povr，
     而 is-custom 取自另一套 native 判定，两者数据源不同，真机上会出现
     "电源灯关灯=橙底、硬盘灯关灯=白底"的选中态不一致。统一同源自洽。 */
  const markByValue = (el) => {
    if (!el) return;
    var v = String(el.value || '').toLowerCase();
    var native = (v === 'restore' || v === 'auto' || v === 'breathe' || v === '');
    mark(el, native);
  };
  markByValue($('#p-ovr'));
  markByValue($('#d-ovr'));
  mark($('#b-enable'), n.beep);
}

/* 灯光覆盖分段按钮 ↔ 隐藏 select 同步：select.value 是唯一数据源，
   按钮只负责外观与点击；回填配置后调 syncOvrSeg 让选中态跟上。 */
function syncOvrSeg(sel) {
  if (!sel) return;
  var seg = document.querySelector('.ovr-seg[data-for="' + sel.id + '"]');
  if (!seg) return;
  Array.prototype.forEach.call(seg.querySelectorAll('button[data-v]'), function (b) {
    b.setAttribute('aria-pressed', String(b.getAttribute('data-v') === sel.value));
  });
}
function renderConfig(d) {
  /* 电源灯覆盖：默认值 = restore（系统原生原色），老配置照原样回填 */
  $('#p-ovr').value = (d.conf.led_override || {}).power || 'restore';
  /* 硬盘灯覆盖：auto / breathe 与 restore 是同一个行为（绿交回 ata、红灭），
     界面只留「系统原生（原色）」一项，老配置里的旧值一律归一到 restore 显示。
     （auto 只是每拍纠偏、restore 写一次放手，观感相同，摆两个选项纯属冗余） */
  let sataOvr = (d.conf.led_override || {}).sata || 'restore';
  if (sataOvr === 'breathe' || sataOvr === 'auto') sataOvr = 'restore';
  $('#d-ovr').value = sataOvr;

  /* 灯光覆盖分段按钮：从 select 现值同步 aria-pressed（select 是数据载体，按钮只是外观） */
  syncOvrSeg($('#p-ovr'));
  syncOvrSeg($('#d-ovr'));
  $('#p-ovr').dataset.applied = $('#p-ovr').value;
  $('#d-ovr').dataset.applied = $('#d-ovr').value;

  /* 风扇：温控表单已拆成独立卡片（fan-curve），这里只回填策略状态，
     避免设备实际跑 performance/custom/native 时按钮仍高亮「静音」。 */
  const fanConf = d.conf.fan || {};
  if (fanConf.TEMP_PROFILE) setFanProfile(fanConf.TEMP_PROFILE);
  ['HDD', 'CPU'].forEach(function (prefix) {
    const box = fanCurve[prefix.toLowerCase()];
    FAN_KEYS.forEach(function (k) {
      const v = fanConf[prefix + '_' + k.toUpperCase()];
      if (v !== undefined && v !== null && !Number.isNaN(Number(v))) box[k] = Number(v);
    });
  });
  renderCurveInputs();

  /* 蜂鸣器 */
  const bp = d.conf.beep || {};
  savedBeepMs = bp.beep_ms || DEFAULT_BEEP_MS;
  $('#b-ms').value = savedBeepMs;
  $('#b-ms-v').textContent = savedBeepMs;
  /* 0.0.4.6：HTML 里初始值是占位「—」，避免刷新先闪默认时长再跳真机值；
     首帧填入真实配置后去掉 pending-init，数值才显示。 */
  $('#b-ms-v').classList.remove('pending-init');
  paintRange($('#b-ms'));
  $('#b-enable').checked = String(bp.BEEP_PROMPT === undefined
    ? (bp.BEEP_BOOT === undefined ? 1 : bp.BEEP_BOOT)
    : bp.BEEP_PROMPT) !== '0';
  syncSwitch($('#b-enable'));
  /* 原生 / 改过的标识（灯光两项 + 提示音开关） */
  paintNative(d.native);

  /* 定时开关机 */
  const sc = d.conf.power_schedule || {};
  $('#sch-enable').checked = sc.enabled === '1';
  syncSwitch($('#sch-enable'));
  $('#sch-shutdown').value = sc.shutdown_time || '';
  $('#sch-boot').value = sc.boot_time || '';
  const schHint = $('#sch-hint');
  /* 不在这里堆解释性提示文字，只保留一个空值占位，避免卡内信息噪音 */
  schHint.textContent = '—';
  /* 0.0.2.7 开关打开时刷新「距下次关机」倒计时（关闭态由 CSS 显示「已关闭」） */
  updateSchCountdown();

  /* 端口 */
  if (d.port) $('#port-v').value = d.port;
}

/* 0.0.2.7 「距下次关机」倒计时：开关打开且有合法关机时间时，把 #sch-hint
   的原生文本刷成「X小时Y分」；关闭态 CSS 会把原生文本 font-size:0 隐藏并由
   ::after 显示「已关闭」，故关闭态无需在此写值。已过当日关机时刻按次日计算。 */
function updateSchCountdown() {
  var hint = $('#sch-hint');
  var en = $('#sch-enable');
  var tv = ($('#sch-shutdown') && $('#sch-shutdown').value || '').trim();
  if (!hint || !en || !en.checked || !/^\d{1,2}:\d{2}$/.test(tv)) return;
  var p = tv.split(':');
  var hh = parseInt(p[0], 10), mm = parseInt(p[1], 10);
  if (hh > 23 || mm > 59) return;
  var now = new Date();
  var target = new Date(now);
  target.setHours(hh, mm, 0, 0);
  if (target <= now) target.setDate(target.getDate() + 1);
  var mins = Math.floor((target - now) / 60000);
  /* 不足 1 分钟时 Math.floor 会得到 0，原来直接拼成「0分」——
     看起来像倒计时坏了。这里改成明确的「不足1分」，仍沿用「X分」的数字口径。 */
  if (mins < 1) {
    hint.textContent = '不足1分';
    return;
  }
  var h = Math.floor(mins / 60), m = mins % 60;
  hint.textContent = h > 0 ? (h + '小时' + (m > 0 ? m + '分' : '')) : (m + '分');
}
/* 每秒刷新；开关/时间变化后立即刷一次（onchange 由下方 applyPowerSchedule 链路驱动，
   这里额外绑定一次 change 让倒计时即时响应，不改变下发逻辑）。 */
/* 隐藏标签时 S2TickHub 统一暂停，回来补一拍 */
S2TickHub.add(updateSchCountdown);
if (typeof $ === 'function') {
  var _schEn = $('#sch-enable'), _schTm = $('#sch-shutdown');
  if (_schEn) _schEn.addEventListener('change', updateSchCountdown);
  if (_schTm) _schTm.addEventListener('change', updateSchCountdown);
}

/* 服务 / 状态的中文名：界面是给人看的，不把 systemd 的英文名和 active/inactive 直接摆出来。
   没在表里的仍显示原名（自建或新加的服务不会因此消失）。 */
const SVC_NAME = {
  's2hw-daemon': '硬件守护',
  's2hw-agent': '硬件代理',
  's2-power-schedule': '定时开关机',
  's2-power-shutdown': '定时关机',
  's2-power-boot': '定时开机',
  'usb-uas-fix': 'USB 兼容',
  'usb-uas-reload': 'USB 热插拔监听',
  'led-indicator': '指示灯',
  's2hw-led': '指示灯',
  'beep': '蜂鸣提示'
};
const SVC_STATE = {
  active: '运行中', done: '已执行', idle: '未启用',
  inactive: '未运行', activating: '启动中', deactivating: '停止中',
  failed: '已失败', dead: '已停止', reloading: '重载中'
};
function svcName(k) {
  const bare = String(k).replace(/\.(service|timer|socket)$/i, '');
  return SVC_NAME[bare] || SVC_NAME[k] || k;
}
function svcState(v) {
  return SVC_STATE[String(v).trim()] || v;
}
/* 0.0.3.0 一次性(oneshot)灯效服务：开机闪完就退出，未运行是正常终态，
   不能算故障。真机上 systemctl show 的 Type/Result 有时读不到，后端兜底未必
   命中，这里前端再按服务名白名单兜一层，双保险避免误报「1 项待处理」。 */
const ONESHOT_SVC = /led-boot|led-shutdown|led-indicator|led-standby|led-blink|s2-glow/i;
function isOneshotSvc(k) { return ONESHOT_SVC.test(String(k || '')); }

/* 一个列表：内置服务与自定义模块混排，行结构统一（左名称 / 右状态）。
   排序键 rank：0 异常、1 正常、2 未启用；同 rank 按创建顺序，保持稳定。 */
let svcSeq = 0;
function svcRow(kind, key) {
  const box = $('#s-services');
  const full = kind + ':' + key;
  let s = box.querySelector('span[data-key="' + full.replace(/"/g, '\\"') + '"]');
  if (!s) {
    s = document.createElement('span');
    s.dataset.key = full;
    s.dataset.seq = String(++svcSeq);
    const nm = document.createElement('b'); nm.className = 'nm';
    const st = document.createElement('i'); st.className = 'st';
    s.appendChild(nm); s.appendChild(st);
    box.appendChild(s);
  }
  return s;
}

function sortSvcRows() {
  const box = $('#s-services');
  if (!box) return;
  const rows = Array.from(box.querySelectorAll('span[data-key]'));
  rows.sort((a, b) => (Number(a.dataset.rank) || 0) - (Number(b.dataset.rank) || 0)
                   || (Number(a.dataset.seq) || 0) - (Number(b.dataset.seq) || 0));
  rows.forEach((r) => box.appendChild(r));
}

/* 摘要里的项数把服务与模块合在一起算，避免「有红行但摘要说一切正常」 */
let svcStat = { bad: 0, ok: 0 };
let modStat = { bad: 0, ok: 0 };
let attentionItems = [];   // 只收集真正需要关注的项，给顶栏结论条做 hover 明细
function applySvcSum() {
  const badN = svcStat.bad + modStat.bad;
  const okN = svcStat.ok + modStat.ok;
  /* 0.0.6.4 摘要量化：按实际可见行（服务+模块）算 N/N 正常，隐藏项不计入 */
  const tag = $('#s-tag');
  if (tag) {
    tag.textContent = (badN + okN) ? (okN + ' / ' + (badN + okN) + ' 正常') : '系统正常';
    tag.className = 'hd-tag' + (badN ? ' alert' : '');
  }
  paintSvcSum(badN, okN);
  paintHealth(badN);
  const pa = $('#patches-alert');
  if (pa) pa.hidden = modStat.bad === 0;
  // 服务卡异常角标持续显示，便于发现待处理项
  const sa = $('#svc-alert');
  if (sa) { sa.hidden = badN === 0; sa.title = badN + ' 项待处理'; }
  if (typeof paintStatusStrip === "function") paintStatusStrip(badN);
}

function updateServices(services) {
  const box = $('#s-services');
  const seen = new Set();
  attentionItems = [];
  let okN = 0, badN = 0;
  Object.entries(services).forEach(([k, v]) => {
    seen.add('svc:' + k);
    /* 0.0.4.0：定时开关机是按需功能，未启用（idle/inactive）时不占服务状态一行；
       启用后（active）照常显示。先隐藏已存在的行，避免上次轮询留下的行残留。 */
    if (k === 's2-power-schedule' && (v === 'idle' || v === 'inactive')) {
      const old = box.querySelector('span[data-key="svc:s2-power-schedule"]');
      if (old) old.style.display = 'none';
      return;
    }
    const s = svcRow('svc', k);
    let cls = '', label = '', rank = 1;
    if (v === 'active') { cls = 'on'; label = '运行中'; okN += 1; }
    else if (v === 'done') { cls = 'on'; label = '已执行'; okN += 1; }
    // 0.0.3.0 oneshot 灯效服务未运行 = 开机已正常闪完，不算异常
    else if (isOneshotSvc(k) && (v === 'inactive' || v === 'dead' || v === '未运行')) {
      cls = 'idle'; label = '已执行'; rank = 2; okN += 1;
    }
    else if (v === 'idle') {
      /* 0.0.4.3：服务状态只列已启用项；未启用服务保留 DOM 锚点但不占位，
         后续启用时下一次轮询会照常恢复显示，也不计入正常/异常摘要。 */
      s.className = 'idle'; s.style.display = 'none'; s.dataset.rank = '2'; return;
    }
    else if (v === 'unknown') { s.style.display = 'none'; return; }
    else { cls = 'off'; label = svcState(v); rank = 0; badN += 1;
      attentionItems.push('服务 ' + svcName(k) + '：' + label); }
    s.className = cls;
    s.style.display = '';
    s.dataset.rank = String(rank);
    s.querySelector('.nm').textContent = svcName(k);
    // v1.4.87：异常行右侧从灰字"未运行"改为可点"启用 →"，点击直接下发 service/start
    var stEl = s.querySelector('.st');
    stEl.textContent = label;
    if (cls === 'off' && !s.querySelector('.svc-enable')) {
      var en = document.createElement('button');
      en.className = 'svc-enable'; en.type = 'button'; en.textContent = '启用 →';
      en.title = '启动 ' + svcName(k);
      en.addEventListener('click', (ev) => {
        ev.stopPropagation();
        en.disabled = true; en.textContent = '启动中…';
        toastBusy('正在启动服务…');
        hw('service', { name: k, action: 'start' }, true).then((r) => {
          if (r && r.ok !== false) {
            toast('已启动：' + svcName(k));
            if (typeof refreshFull === 'function') setTimeout(refreshFull, 600);
          } else {
            en.disabled = false; en.textContent = '启用 →';
            toast('启动失败：' + ((r && r.msg) || '未知错误'), false);
          }
        });
      });
      s.appendChild(en);
    } else if (cls !== 'off') {
      var old = s.querySelector('.svc-enable'); if (old) old.remove();
    }
  });
  box.querySelectorAll('span[data-key^="svc:"]').forEach((s) => {
    if (!seen.has(s.dataset.key)) s.remove();
  });
  sortSvcRows();
  svcStat = { bad: badN, ok: okN };
  applySvcSum();
}

/* 0.0.7.31：删除脚本项下方的副信息（大小 · 修改时间）—— 该信息对
   「执行/查看/删除」这些实际动作没有决策价值，却在每个脚本项下面多占
   一行，把脚本列表拉长一倍。列表改为单行，一屏能看到的脚本数翻倍。 */

function scriptActions(row, s, key) {
  /* 行内操作按钮：查看 / 删除 / 运行（按设计图顺序）。复用右键菜单同一套动作，避免逻辑分叉。
     内置脚本不可删除（服务端亦拒绝），.run 查看只读；待安装项不显示运行。 */
  if (row.querySelector('.script-acts')) return;
  const isRun = /\.run$/i.test(s.name);
  const wrap = document.createElement('span');
  wrap.className = 'script-acts';
  const mk = (cls, label, title, fn) => {
    const x = document.createElement('button');
    x.type = 'button';
    x.className = 'script-act ' + cls;
    x.textContent = label;
    x.title = title;
    x.onclick = (e) => { e.stopPropagation(); fn(); };
    wrap.appendChild(x);
    return x;
  };
  const pinned = !!(s.builtin || s.pinned);
  mk('act-view', '查看', s.builtin ? '只读查看内置脚本' : isRun ? '只读查看安装包' : '查看并编辑脚本',
     () => editScript(s, !!s.builtin || isRun));
  const dl = mk('act-del', '删除', pinned ? '随包内置脚本不可删除（随包自带）' : '移入回收站，可还原',
                () => delScript(s));
  if (pinned) { dl.disabled = true; dl.classList.add('is-disabled'); }
  if (!row.classList.contains('pend')) {
    mk('act-run', '运行', '执行此脚本', () => runScript(s.name));
  }
  const acts = row.querySelector('.si-top') ? row.querySelector('.si-top').appendChild(wrap) : row.appendChild(wrap);
  return acts;
}

function renderScripts(list) {
  const box = $('#scripts');
  const existing = {};
  box.querySelectorAll('.script-item').forEach((row) => {
    if (row.dataset.key) existing[row.dataset.key] = row;
  });
  const seen = new Set();
  list.forEach((s) => {
    /* 0.0.4.2：_common.sh 是公共函数库，不是可执行脚本，窗口里不展示，避免误点运行。 */
    if (s.name === '_common.sh') return;
    /* 待安装的卡片 / 模块和普通脚本同名也可能撞，键里带类型前缀把它们分开 */
    const isCard = s.kind === 'card';
    const isMod = s.kind === 'module' || s.kind === 'patchmod';
    const key = (isCard ? 'card:' : isMod ? 'mod:' : 'script:') + s.name;
    seen.add(key);
    let row = existing[key];
    if (!row) {
      row = document.createElement('div');
      row.className = 'script-item';
      row.dataset.key = key;
      const top = document.createElement('div');
      top.className = 'si-top';
      const b = document.createElement('button');
      const kind = document.createElement('span');
      kind.className = 'si-kind';
      top.appendChild(b);
      top.appendChild(kind);
      row.appendChild(top);
      box.appendChild(row);
    }
    row.dataset.name = s.name;
    if (isCard || isMod) {
      const oldSt = row.querySelector('.si-state');
      if (oldSt) oldSt.remove();
    }
    const b = row.querySelector('button');
    const kind = row.querySelector('.si-kind');
    b.dataset.key = key;
    b.dataset.name = s.name;
    if (isCard) {
      b.className = 'pend';
      if (kind) kind.textContent = '待装';
      setIconText(b, 'package', (s.title || s.name) + '（待安装）'
                      + (s.version ? ' v' + s.version : ''));
      b.title = '已从卡片位移除：左键装回，右键丢弃'
                + (s.version ? ' · 版本 ' + s.version : '');
      b.onclick = () => installCard(s);
      b.oncontextmenu = (e) => { e.preventDefault(); showPendingMenu(e, s); };
    } else if (isMod) {
      /* 待安装区里的模块：.run 安装包（kind=module）/ 被删掉的补丁模块整体（kind=patchmod）
         左键装回，右键可丢弃。装回一个安装包只是把它放回清单，不会偷偷执行。 */
      b.className = 'pend';
      if (kind) kind.textContent = '待装';
      setIconText(b, 'package', (s.title || s.name) + '（待安装）'
                      + (s.version ? ' v' + s.version : ''));
      b.title = (s.kind === 'patchmod'
        ? '已从模块区移除：左键装回启用，右键丢弃'
        : '待安装安装包：左键放回清单，右键丢弃')
        + (s.version ? ' · 版本 ' + s.version : '');
      b.onclick = () => restoreModule(s);
      b.oncontextmenu = (e) => { e.preventDefault(); showPendingMenu(e, s); };
    } else {
      /* 0.0.7.43：sh/run 图标与回收站统一 —— .sh 是文档，.run 是立方体。
         内置脚本的「只读」由右侧「脚本」徽标和禁用的删除按钮表达，不再靠 gear 区分。 */
      const icon = /\.run$/i.test(s.name) ? 'package' : 'file';
      b.innerHTML = UIcon(icon);
      const nm = document.createElement('span');
      nm.textContent = s.name + (s.newer ? ' ↑' : '');
      b.appendChild(nm);
      b.className = s.builtin ? 'bi' : (s.newer ? 'up' : '');
      /* 0.0.7.66：脚本行不再显示「安装包 / 脚本」类型徽标（.si-kind 留空，
         由 CSS :empty 隐藏），只保留安装状态徽标；也不再有脚本名悬停提示。 */
      /* 安装状态徽标：已安装 / 未安装 / 内置；外置普通脚本无安装概念不显示。 */
      let st = row.querySelector('.si-state');
      const stMap = {
        installed: ['on', '已安装', '已安装'],
        not_installed: ['off', '未安装', '尚未安装：点「运行」安装'],
        builtin: ['bi', '内置', '随包内置脚本，无需安装'],
      };
      const sm = stMap[s.install_state];
      if (sm) {
        if (!st) {
          st = document.createElement('span');
          st.className = 'si-state';
          if (kind && kind.parentNode) kind.parentNode.insertBefore(st, kind.nextSibling);
          else row.querySelector('.si-top').appendChild(st);
        }
        st.className = 'si-state ' + sm[0];
        st.textContent = sm[1];
        st.title = sm[2];
      } else if (st) {
        st.remove();
      }
      b.onclick = () => runScript(s.name);
      b.oncontextmenu = (e) => { e.preventDefault(); showScriptMenu(e, s); };
    }
    scriptActions(row, s, key);
  });
  Object.keys(existing).forEach((key) => {
    if (!seen.has(key)) existing[key].remove();
  });
}

/* 待安装区里的卡片：左键装回卡片位，右键可丢弃（真正删掉本体） */
async function installCard(s) {
  toastBusy('正在安装卡片…');
  const r = await api('/api/cards/install', { id: s.name }, );
  if (!r || !r.ok) return toast((r && r.msg) || '安装失败', false);
  toast(r.msg || '已安装', true);
  setTimeout(() => location.reload(), 600);
}

async function discardCard(s) {
  if (!(await askConfirm('丢弃「' + (s.title || s.name) + '」？\n这份会永久删掉，要装回只能重新导入安装包。',
      { title: '丢弃这张卡片', ok: '丢弃', danger: true }))) return;
  toastBusy('正在丢弃卡片…');
  const r = await api('/api/cards/discard', { id: s.name }, );
  toast((r && r.msg) || '丢弃完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.scripts) renderScripts(r.scripts);
    location.reload();
  }
}

/* 待安装区里的模块（.run 安装包 / 被删掉的补丁模块整体）：左键装回 */
async function restoreModule(s) {
  toastBusy('正在装回模块…');
  const r = await api('/api/modules/restore', { name: s.name, kind: s.kind }, );
  toast((r && r.msg) || '装回完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.scripts) renderScripts(r.scripts);
    refreshFull();
  }
}

async function discardPendingModule(s) {
  if (!(await askConfirm('丢弃「' + (s.title || s.name) + '」？\n这份会永久删掉，要装回只能重新导入安装包。',
      { title: '丢弃这个模块', ok: '丢弃', danger: true }))) return;
  toastBusy('正在丢弃模块…');
  const r = await api('/api/modules/discard', { name: s.name, kind: s.kind }, );
  toast((r && r.msg) || '丢弃完成', !!(r && r.ok));
  if (r && r.ok && r.scripts) renderScripts(r.scripts);
}

function showPendingMenu(e, s) {
  ctxMenu.innerHTML = '';
  const isMod = s.kind === 'module' || s.kind === 'patchmod';
  const ins = document.createElement('button');
  setIconText(ins, 'package', isMod
    ? (s.kind === 'patchmod' ? '搬回模块区并启用' : '放回清单')
    : '安装到卡片位');
  ins.onclick = () => { hideMenu(); isMod ? restoreModule(s) : installCard(s); };
  ctxMenu.appendChild(ins);
  if (!s.pinned) {
    const del = document.createElement('button');
    setIconText(del, 'trash', '丢弃（删除本体）');
    del.className = 'danger';
    del.onclick = () => { hideMenu(); isMod ? discardPendingModule(s) : discardCard(s); };
    ctxMenu.appendChild(del);
  }
  const vis = document.createElement('div');
  vis.className = 'ctx-info';
  vis.textContent = (isMod
    ? (s.kind === 'patchmod' ? '待安装模块 · ' : '待安装安装包 · ') + (s.title || s.name)
    : '待安装卡片 · ' + s.name) + (s.version ? ' · v' + s.version : '')
    + (s.pinned ? ' · 随包内置不可丢弃' : '');
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}

/* ---------- 回收站（已装区历史归档 + 用户主动删除的脚本） ---------- */
let trashItems = [];

async function loadTrash() {
  try {
    const r = await api('/api/installed/list', {});
    if (r && r.ok) renderTrash(r.items || []);
  } catch (e) { /* 回收站读不到不影响主面板 */ }
}

function renderTrash(items) {
  trashItems = items || [];
  const n = $('#trash-n');
  if (n) n.textContent = trashItems.length;
  const hd = $('#trash-hd');
  if (hd) {
    hd.classList.toggle('empty', !trashItems.length);
    hd.title = trashItems.length
      ? '回收站（' + trashItems.length + ' 项）：删掉的脚本 / 安装包在这里，可还原或彻底删除'
      : '回收站是空的';
  }
  /* 背面标题右侧的计数：只在回收站那一面时更新 */
  const meta = $('#scripts-back-meta');
  const tb = $('#trash-body');
  if (meta && tb && !tb.hidden) {
    meta.textContent = trashItems.length ? trashItems.length + ' 项' : '空';
  }
  const list = $('#trash-list');
  if (!list) return;
  list.innerHTML = '';
  /* 0.0.7.43：空状态说清楚「这里会出现什么」，
     同时把底部两个批量按钮禁用 —— 空回收站里点「全部还原」只会弹一句
     「回收站是空的」，不如一开始就不给点。 */
  ['#trash-rest-all', '#trash-del-all'].forEach((sel) => {
    const b = $(sel);
    if (b) b.disabled = !trashItems.length;
  });
  if (!trashItems.length) {
    const empty = document.createElement('div');
    empty.className = 'trash-empty';
    empty.textContent = '回收站是空的。删掉的脚本和安装包会先放到这里，随时可以还原。';
    list.appendChild(empty);
    return;
  }
  trashItems.forEach((t) => {
    const isScript = t.kind === 'script';
    const isSh = isScript && /\.sh$/i.test(t.title || t.name);
    const row = document.createElement('div');
    row.className = 'trash-row';
    /* 左列：图标 + 名称 + 来源标记，右列：行内操作，保证多行按钮垂直对齐 */
    const main = document.createElement('div');
    main.className = 'trash-main';
    const b = document.createElement('button');
    b.className = 'trash-item';
    setIconText(b, isSh ? 'file' : t.kind === 'patchmod' ? 'module' : 'package', (t.title || t.name)
                    + (t.version ? ' v' + t.version : ''));
    b.title = (isScript
        ? (isSh ? '手动删除的脚本' : '手动删除的安装包')
        : (t.kind === 'patchmod' ? '模块整体（已从模块区收走）' : '安装包（装完已从清单收走）'));
    b.onclick = () => restoreTrash(t);
    b.oncontextmenu = (e) => { e.preventDefault(); showTrashMenu(e, t); };
    main.appendChild(b);
    /* 装完自动收走的条目带绿勾；用户主动删掉的不带，两者一眼可分 */
    if (!isScript) {
      const ck = document.createElement('span');
      ck.className = 'trash-check';
      ck.textContent = '✓';
      ck.title = '已安装过';
      main.appendChild(ck);
    }
    row.appendChild(main);
    const acts = document.createElement('div');
    acts.className = 'trash-row-acts';
    const rb = document.createElement('button');
    rb.type = 'button';
    rb.className = 'trash-act';
    rb.textContent = '还原';
    rb.title = isScript ? '还原到脚本区' : '还原到清单 / 模块区';
    rb.onclick = (e) => { e.stopPropagation(); restoreTrash(t); };
    acts.appendChild(rb);
    const db = document.createElement('button');
    db.type = 'button';
    db.className = 'trash-act danger';
    db.textContent = '删除';
    db.title = '从回收站彻底删除，不可恢复';
    db.onclick = (e) => { e.stopPropagation(); discardTrash(t); };
    acts.appendChild(db);
    row.appendChild(acts);
    list.appendChild(row);
  });
}

async function restoreTrash(t) {
  toastBusy('正在还原…');
  const r = await api('/api/installed/restore', { name: t.name, kind: t.kind || '' }, );
  toast((r && r.msg) || '还原完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.items) renderTrash(r.items);
    if (r.scripts) renderScripts(r.scripts);
    refreshFull();
  }
}

async function discardTrash(t) {
  if (!(await askConfirm('彻底删除「' + (t.title || t.name) + '」？\n回收站里这份会永久删掉；已经装好的不受影响。',
      { title: '彻底删除', ok: '彻底删除', danger: true }))) return;
  toastBusy('正在删除…');
  const r = await api('/api/installed/discard', { name: t.name, kind: t.kind || '' }, );
  toast((r && r.msg) || '删除完成', !!(r && r.ok));
  if (r && r.ok) {
    if (r.items) renderTrash(r.items);
    if (r.scripts) renderScripts(r.scripts);
  }
}

async function trashAll(kind) {
  const label = kind === 'restore' ? '全部还原' : '全部清空';
  if (!trashItems.length) return toast('回收站是空的，没有可' + (kind === 'restore' ? '还原' : '清空') + '的内容', 'info');
  /* 0.0.7.43：原来「清空」要连点两次确认（第二次还是「再确认一次：真的…」）。
     连着两个一模一样的对话框只会训练用户无脑点确定，反而更危险；
     合成一次，把数量、后果、不可恢复三件事一次说清。 */
  const warn = kind === 'restore'
    ? '把回收站里 ' + trashItems.length + ' 项全部还原？\n安装包回到清单，脚本回到原目录，需要时自己再运行。'
    : '清空回收站？里面 ' + trashItems.length + ' 项将被永久删除，无法恢复。\n已装好的不受影响，只是从回收站消失。';
  if (!(await askConfirm(warn, kind === 'restore'
      ? { title: '全部还原', ok: '全部还原' }
      : { title: '清空回收站', ok: '清空', danger: true }))) return;
  toastBusy('正在' + label + '…');
  const r = await api('/api/installed/' + kind + '_all', {}, );
  toast((r && r.msg) || (label + '完成'), !!(r && r.ok));
  if (r && r.items) renderTrash(r.items);
  if (r && r.scripts) renderScripts(r.scripts);
  if (r && r.ok) refreshFull();
}

function showTrashMenu(e, t) {
  ctxMenu.innerHTML = '';
  const back = document.createElement('button');
  setIconText(back, 'restore', t.kind === 'script' ? '还原到脚本区'
              : t.kind === 'patchmod' ? '还原并重新启用' : '还原到清单');
  back.onclick = () => { hideMenu(); restoreTrash(t); };
  ctxMenu.appendChild(back);
  const del = document.createElement('button');
  setIconText(del, 'trash', '彻底删除');
  del.className = 'danger';
  del.onclick = () => { hideMenu(); discardTrash(t); };
  ctxMenu.appendChild(del);
  const vis = document.createElement('div');
  const src = t.kind === 'script'
    ? (/\.sh$/i.test(t.title || t.name) ? '手动删除的脚本' : '手动删除的安装包')
    : (t.kind === 'patchmod' ? '模块整体' : '装完收走的安装包');
  vis.className = 'ctx-info';
  vis.textContent = '回收站 · ' + src + ' · '
                    + (t.title || t.name) + (t.version ? ' · v' + t.version : '');
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}

/* ---------- 脚本卡翻面：正面清单 / 背面回收站·提权确认卡 ----------
   和风扇卡的「自定义」同一个交互：卡片原地翻面换内容，卡片高度不变。
   背面只有一个面，回收站和提权确认卡同一时间只显示一个。 */
function flipScripts(back, mode) {
  const card = $('#card-scripts');
  if (!card) return;
  const front = card.querySelector('.flip-front');
  const backface = $('#scripts-backface');
  const body = $('#trash-body');
  const rc = $('#run-confirm');
  const isTrash = mode !== 'confirm';
  if (back) {
    if (body) body.hidden = !isTrash;
    if (rc) {
      rc.hidden = isTrash;
      rc.setAttribute('aria-hidden', isTrash ? 'true' : 'false');
    }
    const t = $('#scripts-back-title');
    if (t) t.textContent = isTrash ? '回收站' : '提权确认';
    const meta = $('#scripts-back-meta');
    if (meta) {
      /* 提权确认面不再在标题行重复「输入 yes 后以 root 运行」——
         那句话已经写在确认卡底部，重复一遍只会让标题行更挤。 */
      meta.textContent = isTrash
        ? (trashItems.length ? trashItems.length + ' 项' : '空')
        : '';
    }
    card.classList.add('is-back');
    if (backface) { backface.setAttribute('aria-hidden', 'false'); backface.inert = false; }
    if (front) front.inert = true;
    if (isTrash) loadTrash();
  } else {
    card.classList.remove('is-back');
    if (backface) { backface.setAttribute('aria-hidden', 'true'); backface.inert = true; }
    if (front) front.inert = false;
    if (rc) { rc.hidden = true; rc.setAttribute('aria-hidden', 'true'); }
  }
  const hd = $('#trash-hd');
  if (hd) hd.setAttribute('aria-pressed', back && isTrash ? 'true' : 'false');
}

function bindTrash() {
  const hd = $('#trash-hd');
  const body = $('#trash-body');
  if (!hd || !body) return;
  /* 背面初始不可交互，避免翻回正面后还能点到看不见的按钮 */
  const backface = $('#scripts-backface');
  if (backface) backface.inert = true;
  hd.onclick = () => flipScripts(true, 'trash');
  const bk = $('#scripts-back-btn');
  if (bk) bk.onclick = () => flipScripts(false);
  const ra = $('#trash-rest-all');
  if (ra) ra.onclick = () => trashAll('restore');
  const da = $('#trash-del-all');
  if (da) da.onclick = () => trashAll('discard');
}

/* ---------- 脚本右键菜单（编辑 / 删除） ---------- */
const ctxMenu = document.createElement('div');
ctxMenu.id = 'ctxmenu';
ctxMenu.className = 'ctxmenu';
document.body.appendChild(ctxMenu);

function showScriptMenu(e, s) {
  ctxMenu.innerHTML = '';
  const isRun = /\.run$/i.test(s.name);
  const pinned = !!(s.builtin || s.pinned);
  if (pinned) {                                   // 内置 / 随包固化脚本：只读查看
    const vw = document.createElement('button');
    setIconText(vw, 'eye', '查看');
    vw.onclick = () => { hideMenu(); editScript(s, true); };
    ctxMenu.appendChild(vw);
  } else {
    if (!isRun) {                                 // .run 是自解压包，不能当文本编辑
      const ed = document.createElement('button');
      setIconText(ed, 'edit', '编辑');
      ed.onclick = () => { hideMenu(); editScript(s, false); };
      ctxMenu.appendChild(ed);
    }
    const del = document.createElement('button');
    setIconText(del, 'trash', '移入回收站');
    del.className = 'danger';
    del.onclick = () => { hideMenu(); delScript(s); };
    ctxMenu.appendChild(del);
  }
  const vis = document.createElement('div');
  vis.className = 'ctx-info';
  vis.textContent = (s.builtin ? '内置脚本（只读）' : s.pinned ? '随包脚本（只读）' : isRun ? '安装包' : '脚本') + ' · ' + s.name;
  ctxMenu.appendChild(vis);
  ctxMenu.style.display = 'block';
  const r = ctxMenu.getBoundingClientRect();
  ctxMenu.style.left = Math.max(4, Math.min(e.clientX, window.innerWidth - r.width - 8)) + 'px';
  ctxMenu.style.top = Math.max(4, Math.min(e.clientY, window.innerHeight - r.height - 8)) + 'px';
}
function hideMenu() {
  ctxMenu.style.display = 'none';
}
document.addEventListener('click', (e) => {
  if (!ctxMenu.contains(e.target)) hideMenu();
});
document.addEventListener('contextmenu', (e) => {
  if (!e.target.closest('#scripts button') && !e.target.closest('.trash-list .trash-item')) hideMenu();
});
window.addEventListener('blur', hideMenu);

/* ---------- 脚本编辑弹窗 ---------- */
var editPrevFocus = null;
var editOriginalContent = null;
async function closeEdit(force) {
  var edit = $('#edit'), ta = $('#edit-ta');
  if (!force && edit && edit.classList.contains('open') && ta && !ta.readOnly && ta.value !== editOriginalContent) {
    if (!(await askConfirm('脚本有未保存的改动。放弃改动并关闭吗？',
        { title: '放弃改动', ok: '放弃改动', danger: true }))) return false;
  }
  if (edit) { edit.classList.remove('open'); edit.setAttribute('aria-hidden', 'true'); }
  // v1.4.91：关闭后把焦点还给打开弹窗的按钮，键盘用户不丢位置
  if (editPrevFocus && editPrevFocus.focus) { try { editPrevFocus.focus(); } catch (e) {} }
  editPrevFocus = null;
  editOriginalContent = null;
  return true;
}
async function editScript(s, readonly) {
  editPrevFocus = document.activeElement;
  const r = await api('/api/script/get?name=' + encodeURIComponent(s.name), null, );
  if (!r.ok) return toast(r.msg, false);
  const ro = readonly || r.builtin;
  $('#edit-name').textContent = r.name;
  $('#edit-size').textContent = r.size + ' B';
  $('#edit-name').dataset.name = r.name;
  $('#edit-ta').value = r.content;
  editOriginalContent = r.content;
  $('#edit-ta').readOnly = ro;
  var dirty = $('#edit-dirty'); if (dirty) dirty.hidden = true;
  /* v2.8：代码查看器 — 行号 + 只读/编辑切换 + 文件类型徽标 */
  const isRun = /\.run$/i.test(r.name);
  const kind = $('#edit-kind'); if (kind) kind.textContent = isRun ? '安装包' : '.sh';
  const roPill = $('#edit-ro'); if (roPill) roPill.hidden = !ro;
  const lines = String(r.content).split('\n');
  const view = $('#edit-view');
  if (view) {
    const frag = document.createDocumentFragment();
    lines.forEach((ln, i) => {
      const row = document.createElement('span');
      row.className = 'code-row';
      const no = document.createElement('span');
      no.className = 'code-no';
      no.textContent = String(i + 1);
      const code = document.createElement('code');
      code.className = 'code-ln' + (/^\s*(#|$)/.test(ln) ? ' is-cmt' : '');
      code.textContent = ln;
      row.appendChild(no); row.appendChild(code); frag.appendChild(row);
    });
    view.replaceChildren(frag);
  }
  const cnt = $('#edit-lines'); if (cnt) cnt.textContent = lines.length + ' 行';
  $('#edit').classList.toggle('is-ro', ro);
  $('#edit-save').style.display = ro ? 'none' : '';
  const footBtn = $('#edit .btns .cancel'); if (footBtn) footBtn.textContent = ro ? '关闭' : '取消';
  $('#edit .help').textContent = ro
    ? '只读查看。要改动请另存为新脚本后上传。'
    : '覆盖写入原文件，立即生效。';
  $('#edit').classList.add('open');
  $('#edit').setAttribute('aria-hidden', 'false');
  const focusEl = ro ? view : $('#edit-ta');
  if (focusEl && focusEl.focus) focusEl.focus();
}
async function delScript(s) {
  /* 删除只需进回收站，可还原、可彻底删除，不再弹确认打断操作。 */
  toastBusy('正在移入回收站…');
  const r = await api('/api/script/delete', { name: s.name }, );
  toast(r.msg || '已移入回收站', r.ok);
  if (r && r.ok) {
    if (r.scripts) renderScripts(r.scripts);
    if (r.items) renderTrash(r.items); else loadTrash();
  }
}

/* ---------- 补丁模块渲染（数据驱动，注册即出现） ---------- */
function patchServiceLabel(v) {
  if (v === 'active') return '运行中';
  if (v === 'done') return '已执行';
  if (v === 'unknown') return '未安装';
  return v || '-';
}
let _lastPatchesKey = null;
function renderPatches(list, warnings, heal) {
  const card = $('#card-patches');
  const box = $('#patches');
  if (!card || !box) return;
  /* 0.0.7.0：自愈包是 type=patch 单文件包，走脚本窗口体系，不进 patches.d 模块体系。
     这里只在自定义模块里挂一条只读安装记录（始终显示状态），删记录 = 删安装包本体，
     记录随之消失。不碰 install.state / DTB / fnEnv。 */
  const showHeal = !!(heal && heal.present);
  const hasContent = (list && list.length) || (warnings && warnings.length) || showHeal;
  card.style.display = hasContent ? '' : 'none';
  if (!hasContent) { box.innerHTML = ''; _lastPatchesKey = null; return; }
  // 数据未变则跳过重建，这是避免每 10s 页面跳动的关键
  const key = JSON.stringify(list) + '|' + JSON.stringify(warnings) + '|' + JSON.stringify(heal || null);
  if (key === _lastPatchesKey) return;
  _lastPatchesKey = key;
  box.innerHTML = '';
  if (warnings && warnings.length) {
    const w = document.createElement('div');
    w.className = 'pc-warn';
    w.textContent = '补丁模块提示：' + warnings.join('；');
    box.appendChild(w);
  }
  if (showHeal) {
    const hc = document.createElement('div');
    hc.className = 'patch-card' + (heal.installed ? '' : ' off');
    const stateOn = !!heal.installed;
    hc.innerHTML =
      '<div class="pc-hd"><span class="pc-code">S2</span>' +
      '<b class="pc-title">S2自愈包</b>' +
      '<span class="pc-state ' + (stateOn ? 'on' : 'off') + '">' + (stateOn ? '已安装' : '未安装') + '</span></div>' +
      '<details class="pc-detail"><summary>详情</summary>' +
      '<p class="pc-desc">设备树 / fnEnv 引导层自愈安装包，走脚本窗口体系，不属于可启停模块。' +
      (stateOn && heal.version ? ' 已装版本 v' + heal.version + '。' : '') + '</p>' +
      '<pre class="pc-text">' + (stateOn ? '系统已装（install.state 存在）' : '系统未装（无 install.state）') + '</pre>' +
      '</details>' +
      '<div class="pc-ops">' +
      '<button type="button" data-act="heal_del" disabled title="随包固化脚本不可删除（随包自带）">随包内置</button>' +
      '<span class="pc-svc">安装包：' + heal.name + '</span>' +
      '</div>';
    box.appendChild(hc);
  }
  if ((!list || !list.length) && !showHeal) {
    box.innerHTML += '<div class="pc-empty">还没有模块，在脚本窗口装上安装包即可出现。</div>';
    return;
  }
  (list || []).forEach((p) => {
    const card = document.createElement('div');
    card.className = 'patch-card' + (p.enabled ? '' : ' off');
    const svc = Object.entries(p.services || {}).map(([k, v]) => svcName(k) + ' ' + patchServiceLabel(v)).join('　') || '没有常驻服务';
    const txt = (p.status && p.status.text) ? p.status.text : (p.status && p.status.deployed ? '已部署' : '未部署');
    card.innerHTML =
      '<div class="pc-hd"><span class="pc-code">' + p.code + '</span>' +
      '<b class="pc-title">' + p.title + '</b>' +
      '<span class="pc-state ' + (p.enabled ? 'on' : 'off') + '">' + (p.enabled ? '已启用' : '未启用') + '</span></div>' +
      '<details class="pc-detail"><summary>详情</summary>' +
      '<p class="pc-desc">' + p.desc + '</p>' +
      '<pre class="pc-text">' + txt + '</pre>' +
      '</details>' +
      '<div class="pc-ops">' +
      '<button data-id="' + p.id + '" data-act="apply"' + (p.enabled ? ' disabled' : '') + '>启用</button>' +
      '<button data-id="' + p.id + '" data-act="remove"' + (p.enabled ? '' : ' disabled') + '>停用</button>' +
      '<button data-id="' + p.id + '" data-title="' + p.title + '" data-act="remove_module" class="danger">删除</button>' +
      '<span class="pc-svc">服务：' + svc + '</span>' +
      '</div>';
    box.appendChild(card);
  });
  box.querySelectorAll('button[data-act]').forEach((b) => {
    if (b.disabled) return;
    b.onclick = async () => {
      /* 0.0.7.42：删除自愈包记录 = 把安装包移入回收站，记录随之隐藏；
         不碰 install.state / DTB / fnEnv（各走各的体系）。与脚本窗口同一口径。 */
      if (b.dataset.act === 'heal_del') {
        const nm = (heal && heal.name) || 'S2自愈包-1.1.17-r10.run';
        const _o = b.textContent;
        b.disabled = true; b.classList.add('is-busy'); b.textContent = '移入中…';
        toastBusy('正在移入回收站…');
        try {
          const r = await api('/api/script/delete', { name: nm }, );
          toast(r.msg || (r.ok ? '已移入回收站' : '移入失败'), r.ok);
          if (r && r.items) renderTrash(r.items); else loadTrash();
        } finally {
          b.textContent = _o; b.classList.remove('is-busy'); b.disabled = false;
        }
        refreshFull();
        return;
      }
      if (b.dataset.act === 'remove_module' &&
          !(await askConfirm('确认移除「' + (b.dataset.title || b.dataset.id) + '」？\n'
                   + '会先把系统恢复成装之前的样子，安装包移到待安装区（不删除），随时可以装回。\n'
                   + '彻底删除请在脚本窗口右键「丢弃」。',
                   { title: '移除模块', ok: '移除' }))) return;
      /* 0.0.6.9：模块操作要走 <script> 的 enable/disable 序列，后端耗时较长。
         点击瞬间先锁定按钮并给出「处理中…」，不等 await 才反馈。 */
      const _orig = b.textContent;
      b.disabled = true; b.classList.add('is-busy'); b.textContent = '处理中…';
      try {
        await hw('patch', { id: b.dataset.id, action: b.dataset.act });
      } finally {
        b.textContent = _orig; b.classList.remove('is-busy');
        /* refreshFull 会重建卡片并解锁；这里先解锁，失败时按钮可重试。 */
        b.disabled = false;
      }
      refreshFull();
    };
  });
}

/* 自定义模块行：与内置服务同一个列表（#s-services），同一套行结构，一起排序。
   列所有已启用的补丁模块：
     - 带系统服务的（USB兼容/setmac守卫）：按 service 状态显示 运行中/已完成/异常
     - 纯 udev/脚本型（SATA兼容）：没 services，显示「已部署」
   0.0.4.3 起未启用模块不再占位显示；纯卡片类补丁（无 SCRIPT）不混进来。 */
function updateModuleRows(patches) {
  const box = $('#s-services');
  if (!box) return;
  const seen = new Set();
  let okN = 0, badN = 0;
  (patches || []).forEach((p) => {
    const id = p.id || p.title;
    seen.add('mod:' + id);
    const s = svcRow('mod', id);
    const svcs = p.services || {};
    const names = Object.keys(svcs);
    let cls = '', text = '', rank = 1;
    if (!p.enabled) {
      /* 0.0.4.3：未启用自定义模块与未启用内置服务同口径，保留 DOM 锚点但不显示。 */
      s.className = 'idle'; s.style.display = 'none'; s.dataset.rank = '2'; return;
    }
    s.style.display = '';
    if (!names.length) {
      // 无随启服务的模块（如 SATA 兼容：udev 规则型），已部署即绿
      cls = 'on'; text = '已部署'; okN += 1;
    } else {
      // 0.0.3.0 oneshot 灯效服务（led-boot 等）未运行=开机已闪完，属正常，不算异常。
      // 这类服务的 inactive 与 idle 都视为正常终态，避免误报「1 项待处理」。
      const badKinds = names.filter((k) => {
        const v = svcs[k];
        if (v === 'active' || v === 'done' || v === 'unknown') return false;
        if (isOneshotSvc(k) && (v === 'inactive' || v === 'dead' || v === 'idle')) return false;
        return true;
      });
      if (badKinds.length) {
        cls = 'off'; rank = 0; badN += 1;
        text = badKinds.map((k) => svcName(k) + '：' + svcState(svcs[k])).join('　');
        attentionItems.push('模块 ' + (p.title || svcName(id)) + '：' + text);
      } else if (names.some((k) => isOneshotSvc(k) && (svcs[k] === 'inactive' || svcs[k] === 'dead' || svcs[k] === 'idle'))) {
        // 0.0.3.0 含 oneshot 正常终态：显示「已执行」绿点，不显示误导性的"未运行"
        cls = 'on'; okN += 1;
        text = '已执行';
      } else {
        cls = 'on'; okN += 1;
        text = names.some((k) => svcs[k] === 'active') ? '运行中' : '已完成';
      }
    }
    s.className = cls;
    s.dataset.rank = String(rank);
    s.querySelector('.nm').textContent = p.title || svcName(id);
    s.querySelector('.st').textContent = text;
  });
  box.querySelectorAll('span[data-key^="mod:"]').forEach((s) => {
    if (!seen.has(s.dataset.key)) s.remove();
  });
  sortSvcRows();
  modStat = { bad: badN, ok: okN };
  applySvcSum();
}

/* ---------- ANSI 流式渲染（跨 chunk 保留颜色状态；先转义防注入） ----------
 * 与一次性 ansi2html 的区别：pty 输出会被拆成多次 chunk，一次 SGR 转义序列
 * 可能正好落在 chunk 边界上（如 "\x1b[3" + "1m"），必须用 _ansiPending 缓存。 */
/* ANSI 色板按主题选：浅色主题用用户指定的日志色板（窗口 #EAF0F7 / 正文 #263C54 /
   信息 #087EAD / 成功 #15966B / 错误 #D64B60）；深色主题仍用原色板。
   主题切换在下次 ansiReset() / 运行脚本时生效。 */
const ANSI_DARK_FG = {30:'#5c6370',31:'#e06c75',32:'#98c379',33:'#e5c07b',34:'#61afef',35:'#c678dd',36:'#56b6c2',37:'#d0d0d0',
            90:'#7f848e',91:'#ff5c5c',92:'#7ee787',93:'#ffab70',94:'#79c0ff',95:'#d2a8ff',96:'#56d4dd',97:'#ffffff'};
const ANSI_DARK_BG = {40:'#3b4048',41:'#7f1d1d',42:'#1f4d2a',43:'#6d4d1a',44:'#1e3a5f',45:'#5a2e5a',46:'#1f4d4d',47:'#4d4d4d',
            100:'#3b4048',101:'#7f1d1d',102:'#1f4d2a',103:'#6d4d1a',104:'#1e3a5f',105:'#5a2e5a',106:'#1f4d4d',107:'#4d4d4d'};
const ANSI_LIGHT_FG = {30:'#637A94',31:'#D64B60',32:'#15966B',33:'#a66800',34:'#087EAD',35:'#7c3aed',36:'#087EAD',37:'#263C54',
            90:'#637A94',91:'#D64B60',92:'#15966B',93:'#a66800',94:'#087EAD',95:'#7c3aed',96:'#087EAD',97:'#263C54'};
const ANSI_LIGHT_BG = {40:'#DCE5EF',41:'#FBE6EA',42:'#E6F5EF',43:'#FFF7E6',44:'#E6F1F7',45:'#F3EEFE',46:'#E6F1F7',47:'#FFFFFF',
            100:'#DCE5EF',101:'#FBE6EA',102:'#E6F5EF',103:'#FFF7E6',104:'#E6F1F7',105:'#F3EEFE',106:'#E6F1F7',107:'#FFFFFF'};
function ansiPalette() {
  const dark = document.documentElement && document.documentElement.dataset.theme === 'dark';
  return dark ? { fg: ANSI_DARK_FG, bg: ANSI_DARK_BG } : { fg: ANSI_LIGHT_FG, bg: ANSI_LIGHT_BG };
}
let _ansiFg = null, _ansiBg = null, _ansiBold = false, _ansiSpanOpen = false, _ansiPending = '';

function ansiReset() {
  _ansiFg = _ansiBg = null; _ansiBold = false; _ansiSpanOpen = false; _ansiPending = '';
}

/* 处理一段来自 pty 的文本，返回可追加到 logbox innerHTML 的 HTML 片段 */
function ansiAppend(text) {
  const pal = ansiPalette(), FG = pal.fg, BG = pal.bg;
  text = _ansiPending + String(text);
  _ansiPending = '';
  /* pty 输出的 \r\n 归一化为 \n，孤立 \r 去掉（CSS pre-wrap 会把 \r 渲染成奇怪符号） */
  text = text.replace(/\r\n/g, '\n').replace(/\r/g, '');
  let out = '', i = 0;
  const n = text.length;
  const close = () => { if (_ansiSpanOpen) { out += '</span>'; _ansiSpanOpen = false; } };
  const open = () => {
    if (_ansiSpanOpen) return;
    const st = [];
    if (_ansiBold) st.push('font-weight:bold');
    if (_ansiFg) st.push('color:' + _ansiFg);
    if (_ansiBg) st.push('background:' + _ansiBg);
    if (st.length) { out += '<span style="' + st.join(';') + '">'; _ansiSpanOpen = true; }
  };
  while (i < n) {
    if (text[i] === '\x1b' && text[i+1] === '[') {
      /* CSI 序列：参数 0-9 ; : = > ? !，终止字节 @-~（包含 m A B C ...） */
      let j = i + 2;
      while (j < n && !(text[j] >= '@' && text[j] <= '~')) j++;
      if (j >= n) { _ansiPending = text.substring(i); break; }
      if (text[j] === 'm') {
        const codes = text.substring(i+2, j).replace(/[^\d;]/g, '').split(';').filter(Boolean).map(Number);
        if (codes.includes(0)) { close(); _ansiFg = _ansiBg = null; _ansiBold = false; }
        if (codes.includes(1)) _ansiBold = true;
        if (codes.includes(22)) _ansiBold = false;
        for (const c of codes) {
          if (FG[c] !== undefined) _ansiFg = FG[c];
          if (BG[c] !== undefined) _ansiBg = BG[c];
          if (c === 39) _ansiFg = null;
          if (c === 49) _ansiBg = null;
        }
      }
      /* 其他 CSI（光标移动 \x1b[K \x1b[1A、隐藏光标 \x1b[?25l 等）整段丢弃 */
      i = j + 1;
    } else if (text[i] === '\x1b' && text[i+1] === ']') {
      /* OSC 序列 \x1b]...BEL 或 \x1b]...\x1b\\，整段丢弃（bash 极少用） */
      let j = i + 2;
      while (j < n && text[j] !== '\x07' && !(text[j] === '\x1b' && text[j+1] === '\\')) j++;
      if (j >= n) { _ansiPending = text.substring(i); break; }
      i = (text[j] === '\x07') ? j + 1 : j + 2;
    } else {
      let j = i;
      while (j < n && text[j] !== '\x1b') j++;
      const chunk = escHtml(text.substring(i, j));
      if (_ansiFg || _ansiBg || _ansiBold) open(); else close();
      out += chunk;
      i = j;
    }
  }
  return out;
}

/* 追加一段 pty 文本到日志框，并防止 DOM 无限膨胀 */
function appendLog(text) {
  const log = $('#log');
  /* 用 insertAdjacentHTML 追加，不再 `innerHTML +=`：
     后者每次都要把整段日志序列化再重新解析一遍，长脚本（几千行输出）
     下越写越慢，是明显的卡顿来源。 */
  const frag = ansiAppend(text);
  /* insertAdjacentHTML 收到空串会抛异常，ansiAppend 对纯控制序列可能返回空 */
  if (frag) log.insertAdjacentHTML('beforeend', frag);
  const alert = $('#term-alert');
  if (alert && /错误|失败|error|fail/i.test(text)) alert.hidden = false;
  /* 超过 200KB 文本时丢掉前半段节点，避免长脚本把 DOM 撑爆。
     按「整个子节点」丢，不再用 slice 切字符串——切片会落在
     `<span style="color:#` 中间，切出破损标签，后续内容会被吞掉或样式错乱。 */
  if (log.textContent.length > 200000) {
    const kids = Array.prototype.slice.call(log.childNodes);
    let acc = 0, keepFrom = kids.length;
    for (let i = kids.length - 1; i >= 0; i--) {
      keepFrom = i;
      acc += (kids[i].textContent || '').length;
      if (acc >= 100000) break;
    }
    for (let i = 0; i < keepFrom; i++) log.removeChild(kids[i]);
  }
}

/* ---------- 脚本执行（pty 交互会话） ---------- */
let pollTimer = null;
let pollGen = 0;       // 轮询代次：stopScriptPoll() 递增，作废在途请求
let curJob = null;     // 当前运行中的 job id，写入输入时用

/* 停掉脚本输出轮询：清定时器 + 代次 +1。
   只清定时器是不够的——如果某一拍已经发出去还没回来，它返回后会再排下一拍，
   于是「任务已结束还在拉」会一直转下去。代次让在途的那一拍自己认输。 */
function stopScriptPoll() {
  pollGen++;
  if (pollTimer) {
    clearTimeout(pollTimer);
    clearInterval(pollTimer);   // 兼容历史上 setInterval 留下的句柄
  }
  pollTimer = null;
}

function termSetRunning(on) {
  const ti = $('#term-input');
  const tk = $('#term-kill');
  if (tk) tk.disabled = !on;
  if (!ti) return;
  ti.disabled = !on;
  ti.value = '';
  ti.placeholder = on
    ? ('脚本运行中：输入应答（回车发送）')
    : '脚本运行时可输入应答';
  if (on) ti.focus();
}

/* ---------- 提权确认卡（run confirm）----------
   点「运行」后嵌在脚本卡里展开的一条确认，不是遮罩弹窗。
   自家安装包（含卡片/模块/升级包）和只读脚本不问；只有外面拿来的脚本会改系统或
   夹带二进制东西时，才把清单摆出来，让用户亲手敲 yes，确认后以 root 运行。
   服务端同样会拦，前端绕不过去。 */
function openRunConfirm(name, risk, opts) {
  const box = $('#run-confirm');
  if (!box) return false;              /* 没这个框就不把人卡死，交给服务端判 */
  opts = opts || {};
  const lv = (risk && risk.level) || 1;
  const items = (risk && risk.items) || [];
  /* 0.0.7.41：标题只说一次「会改动系统」，脚本名单独一行（等宽字体），
     不再出现「「x.sh」会改动系统 + 会改系统」这种同一行重复两遍的写法。
     级别徽标只在「危险」档出现，正常档由警示条本身表达。 */
  $('#rc-title').textContent = name;
  const tag = $('#rc-lv');
  const danger = lv >= 2;
  tag.textContent = danger ? '危险' : '';
  tag.hidden = !danger;
  tag.className = 'rc-lv' + (danger ? ' danger' : '');
  /* 0.0.7.42：确认弹窗即提权确认 —— 输入 yes 后脚本一律以 root 跑，
     不再单独设勾选框（上一版的勾选步骤已被用户要求去掉）。 */
  const ul = $('#rc-list');
  ul.innerHTML = '';
  const src = items.length ? items : ['会写入或删改系统文件'];
  src.forEach((t) => {
    const li = document.createElement('li');
    li.textContent = t;
    ul.appendChild(li);
  });
  const cnt = $('#rc-n');
  if (cnt) cnt.textContent = src.length + ' 项';
  var prevFocus = document.activeElement;
  const inp = $('#rc-input');
  inp.value = '';
  /* 0.0.7.44：确认卡不再在下方撑高卡片，而是和回收站一样翻到背面显示。 */
  flipScripts(true, 'confirm');
  inp.focus();
  /* 继续运行 / 取消都走同一套收尾 —— 翻回正面，焦点回到原按钮。 */
  function closeConfirm() {
    flipScripts(false);
    inp.classList.remove('fb-nudge');
    if (prevFocus && prevFocus.isConnected) prevFocus.focus();
  }
  const go = $('#rc-go');
  /* 没输入够就禁用主按钮：先给「为什么不能点」的视觉答案，
     而不是点下去再弹 toast 说「要先输入 yes」。 */
  function syncGo() {
    const ok = inp.value.trim().toLowerCase() === 'yes';
    if (go.disabled === ok) go.disabled = !ok;
  }
  inp.oninput = syncGo;
  syncGo();
  go.onclick = () => {
    if (inp.value.trim().toLowerCase() !== 'yes') {
      toast('要先在框里输入 yes 才能继续', false);
      inp.classList.remove('fb-nudge'); void inp.offsetWidth; inp.classList.add('fb-nudge');
      inp.focus();
      return;
    }
    closeConfirm();
    runScript(name, true, { root: true });
  };
  inp.onkeydown = (e) => {
    if (e.key === 'Enter') { e.preventDefault(); if (!go.disabled) go.click(); }
  };
  $('#rc-cancel').onclick = () => {
    closeConfirm();
    toast('已取消运行 ' + name, 'info');
  };
  return true;
}

let scriptStarting = '';   // 0.0.7.7：启动请求在途时也算"占用"，防止两个脚本同时被拉起
async function runScript(name, confirmed, opts) {
  /* 0.0.7.7：已有脚本在跑/正在启动时不再静默顶掉，先提示。
     0.0.7.43：这条是「当前不能做」而不是「做失败了」，用橙色提醒；
     红色留给真正的失败，否则用户会以为脚本出错了。 */
  if (curJob || scriptStarting) {
    toast(scriptStarting && !curJob
      ? '「' + scriptStarting + '」正在启动，稍等'
      : '已有脚本在运行，等它结束或点「■ 终止」', 'info');
    return;
  }
  scriptStarting = name;
  try { await runScriptInner(name, confirmed, opts); }
  finally { scriptStarting = ''; }
}
async function runScriptInner(name, confirmed, opts) {
  opts = opts || {};
  toastBusy('正在启动 ' + name + '…');
  /* 先看这个脚本会动什么：自家安装包、只读脚本直接跑；
     未知脚本有写操作/二进制，先亮清单要用户敲 yes（confirmed 才是敲过的）。 */
  if (!confirmed) {
    let risk = null;
    try { risk = await api('/api/script/analyze', { name }); } catch (e) { risk = null; }
    /* 0.0.7.43：不再额外 toast「请先确认改动清单」——
       确认卡已经翻到眼前、输入框已聚焦、卡里写着「输入 yes 后继续」，
       再来一条提示只是重复噪音。 */
    if (risk && risk.ok && risk.need_yes && openRunConfirm(name, risk)) return;
  }
  /* 脚本风险确认由改动清单处理；控制台网页访问口令是操作准入。
     0.0.7.42：只有用户在确认弹窗里勾选了 root 且敲了 yes，才传 root=yes 给服务端；
     服务端仍要求 confirm=yes 二者同时成立才会覆盖 sudo=1。 */
  const r = await api('/api/script/start', {
    name, confirm: confirmed ? 'yes' : '', root: opts.root ? 'yes' : ''
  });
  if (!r.ok) {
    if (r.code === 'need_confirm' && openRunConfirm(name, r.risk, opts)) return;
    return toast(r.msg || '启动失败，请重试', false);
  }
  curJob = r.job;
  ansiReset();
  $('#log').innerHTML = '';
  appendLog('// 正在运行 ' + name + '\r\n');
  toast('已开始运行 ' + name, true);
  termSetRunning(true);
  /* 用 setTimeout 链而不是 setInterval(300)：单次 poll 超过 300ms 时，
     setInterval 会让请求叠在一起，多个响应乱序 appendLog，日志顺序就乱了。
     这里用 busy 标志保证同一时刻只有一拍在飞，回来之后再排下一拍。 */
  stopScriptPoll();
  const gen = pollGen;
  let busy = false;
  const tick = async () => {
    if (gen !== pollGen) return;              // 已被 stopScriptPoll 作废
    if (busy) { pollTimer = setTimeout(tick, 300); return; }
    busy = true;
    let p = null;
    try {
      p = await fetch('/api/script/poll?job=' + encodeURIComponent(r.job)).then((x) => x.json());
    } catch (e) {
      /* 网络抖动不终止轮询：下一拍再试，否则一次断网就再也看不到后续输出 */
    } finally {
      busy = false;
    }
    if (gen !== pollGen) return;
    if (p && p.access_required) { location.replace('/login'); return; }
    if (p && p.data) appendLog(p.data);
    const box = $('#log');
    if (box) box.scrollTop = box.scrollHeight;
    if (p && p.done) {
      stopScriptPoll();
      curJob = null;
      appendLog('\r\n// 运行结束\r\n');
      termSetRunning(false);
      if (typeof recordHistory === 'function') recordHistory(name, p.rc, $('#log') ? $('#log').innerText : '');
      toast(p.rc === 0 ? '脚本运行结束' : '脚本出错，见上方输出', p.rc === 0);
      refreshFull();
      return;
    }
    /* 脚本在跑的时候页面被切到后台也要继续拉（否则切回来会缺一段），
       但降到 1s 一拍，减少后台负载。 */
    pollTimer = setTimeout(tick, document.hidden ? 1000 : 300);
  };
  pollTimer = setTimeout(tick, 300);
}

/* 输入栏仅在脚本运行期间用于应答 stdin。 */
async function termSendLine() {
  const ti = $('#term-input');
  if (!ti) return;
  const v = ti.value;
  if (!v.trim()) return;
  ti.value = '';
  if (!curJob) return toast('先运行脚本，再输入脚本所需的应答', 'info');
  await api('/api/script/write', { job: curJob, data: v + '\n' });
}

/* 背景粒子星座已移除：页面无 #bgfx canvas，原函数虽静默 return 但属死代码。 */

/* range 的蓝色已填充段由 CSS 的 --p 驱动（::-webkit-slider-runnable-track），
   不写这个变量时永远停在默认 50%，只有滑块在动、填充条不动。 */
function paintRange(el) {
  if (!el) return;
  const min = Number(el.min), max = Number(el.max);
  if (!Number.isFinite(min) || !Number.isFinite(max) || max === min) return;
  let pct = (Number(el.value) - min) / (max - min) * 100;
  pct = Math.max(0, Math.min(100, pct));
  el.style.setProperty('--p', pct.toFixed(2) + '%');
  el.setAttribute('aria-valuenow', String(el.value));
}

/* role=switch 的复选框：视觉状态与读屏状态必须同源，回填和交互后都要同步 */
function syncSwitch(el) {
  if (el) el.setAttribute('aria-checked', String(!!el.checked));
}


/* ---------- 事件 ---------- */
function bind() {
  /* ── 蜂鸣器：拖动时锁住刷新，松手（change）即保存，不再需要「应用」按钮 ── */
  $('#b-ms').oninput = (e) => {
    lockConfig();
    $('#b-ms-v').textContent = e.target.value;
    paintRange(e.target);
  };
  $('#b-ms').onchange = async () => {
    const ms = +$('#b-ms').value;
    if (ms === savedBeepMs) { unlockConfig(); return; }
    lockConfig();
    const r = await hw('set_beep', {
      ms: ms,
      enable: $('#b-enable').checked ? 1 : 0,
    });
    if (r && r.ok) {
      savedBeepMs = ms;
    } else {
      /* 保存失败：滑块回滚到设备上的值，界面不撒谎 */
      $('#b-ms').value = savedBeepMs;
      $('#b-ms-v').textContent = savedBeepMs;
      paintRange($('#b-ms'));
    }
    unlockConfig();
    refreshFull();
  };
  $('#b-test').onclick = async () => {
    /* 0.0.3.7：试听只按当前滑块值响一声，不写配置、不保存默认值。
       原来在这里 unlockConfig()，导致试听后 refreshFull() 用后端旧值
       （如默认时长）把滑块覆盖回去——真机复现：拖到 520 试听后弹回默认值。
       试听必须保持锁，让 refreshFull 跳过 renderConfig，滑块停在试听位置。 */
    lockConfig();
    await hw('beep_test', { ms: +$('#b-ms').value });
    refreshFull();
  };
  /* 开关机提示音拨动即保存：只提交开关，时长沿用已保存的值（滑块松手已单独保存）。 */
  $('#b-enable').onchange = async () => {
    const want = $('#b-enable').checked;
    lockConfig();
    toastBusy('正在保存提示音开关…');
    const r = await api('/api/hw', { op: 'set_beep',
      params: { ms: savedBeepMs, enable: want ? 1 : 0 } }, );
    if (r && r.ok) {
      toast('开关机提示音已' + (want ? '开启' : '关闭'), true);
    } else {
      $('#b-enable').checked = !want;        /* 失败：开关退回原位，界面不撒谎 */
      syncSwitch($('#b-enable'));
      toast((r && r.msg) || '保存失败，请重试', false);
    }
    unlockConfig();
    refreshFull();
  };
  /* 两个开关的读屏状态跟随交互即时同步，不等下一轮 refreshFull */
  ['#b-enable', '#sch-enable'].forEach(function (sel) {
    var el = $(sel);
    if (!el) return;
    syncSwitch(el);
    el.addEventListener('change', function () { syncSwitch(this); });
  });

  /* ── 灯光覆盖：分段按钮（外观）↔ select（数据载体）─
     点按钮 → 写入 select.value → 触发 change → 立即下发 set_led_override 生效，
     不再需要「应用」按钮；原生 select 的键盘/脚本改值同样自动生效。 */
  async function applyLedOverride(sel) {
    const prev = sel.dataset.applied || sel.value;
    syncOvrSeg(sel);                 /* 乐观更新：按钮选中态立即跟手 */
    lockConfig();
    const key = sel.id === 'p-ovr' ? 'power' : 'sata';
    const payload = {};
    payload[key] = sel.value;
    const r = await hw('set_led_override', payload);
    if (r && r.ok) sel.dataset.applied = sel.value;
    else { sel.value = prev; syncOvrSeg(sel); }   /* 失败：选中态退回，界面与设备一致 */
    unlockConfig();
    refreshFull();
  }
  $('#p-ovr').onchange = function () { applyLedOverride(this); };
  $('#d-ovr').onchange = function () { applyLedOverride(this); };
  Array.prototype.forEach.call(document.querySelectorAll('.ovr-seg'), function (seg) {
    var sel = document.getElementById(seg.getAttribute('data-for'));
    if (!sel) return;
    seg.addEventListener('click', function (e) {
      var btn = e.target.closest('button[data-v]');
      if (!btn || !seg.contains(btn)) return;
      var v = btn.getAttribute('data-v');
      if (sel.value === v) {
        /* 0.0.7.7：点到当前已选项不再"没反应"：告诉用户它已经是这个状态 */
        var lbl = sel.id === 'p-ovr' ? '电源灯' : '硬盘灯';
        toast(lbl + '已经是「' + btn.textContent.trim() + '」', 'info');
        return;
      }
      sel.dataset.applied = sel.value;
      sel.value = v;
      sel.dispatchEvent(new Event('change', { bubbles: true }));
    });
  });

  /* ── 总览快捷操作：一键推荐 / 全部恢复系统 ── */
  const ovHint = (txt) => {
    const h = $('#ovw-acts-hint');
    if (h) h.textContent = txt;
  };
  $('#ovw-recommend').onclick = async () => {
    unlockConfig();
    const r = await hw('recommend');
    if (r && r.ok) ovHint('已应用推荐');
    refreshFull();
  };
  $('#ovw-restore').onclick = async () => {
    unlockConfig();
    const r = await hw('restore_all');
    if (r && r.ok) ovHint('已恢复系统原生');
    refreshFull();
  };

  /* ── 定时开关机：无应用按钮，顶部开关/时间任一变化即自动生效 ──
     与灯光覆盖一致的即时保存模式：改动后短暂上锁防止轮询覆盖正在编辑的值，
     下发后立即解锁并刷新回填，开关与时间随之下发到硬件，无需再点「应用」。 */
  /* 0.0.7.5：只有顶部开关决定定时开关机是否生效，也只有拨开关才弹提示。
       · 拨开关：下发 enabled + 时间并 apply，弹「已开启 / 已关闭」提示；
       · 改时间：静默（quiet）保存。开关关着 → save_only，只存时间、不生效；
         开关开着 → 静默重应用，让实际计划与界面显示的时间保持一致，但不弹提示。 */
  let schSaveTimer = null;
  let schFromSwitch = false;
  /* 0.0.7.7：保存串行化。上一次保存还没回来时又改了开关/时间，不并发再发一个
     （两个 apply 并发会在设备上互相清掉 RTC 闹钟），而是记下来，等它回来再按最新值补发一次。 */
  let schBusy = false, schAgain = false, schAgainSwitch = false;
  async function applyPowerSchedule() {
    if (schBusy) {
      schAgain = true;
      if (schFromSwitch) schAgainSwitch = true;
      schFromSwitch = false;
      return;
    }
    schBusy = true;
    try { await applyPowerScheduleOnce(); }
    finally {
      schBusy = false;
      if (schAgain) {
        schAgain = false;
        schFromSwitch = schAgainSwitch;
        schAgainSwitch = false;
        applyPowerSchedule();
      }
    }
  }
  async function applyPowerScheduleOnce() {
    const fromSwitch = schFromSwitch;
    schFromSwitch = false;
    const on = $('#sch-enable').checked;
    /* 0.0.7.7：锁一直保持到结果回来，避免中途的轮询把开关弹回旧状态（闪一下） */
    const r = await hw('set_power_schedule', {
      enabled: on ? 1 : 0,
      shutdown_time: $('#sch-shutdown').value,
      boot_time: $('#sch-boot').value,
      save_only: (!fromSwitch && !on) ? 1 : 0,
    }, !fromSwitch);
    /* 改时间是静默的：失败时仍要让用户知道，否则会以为已保存 */
    if (!fromSwitch && r && !r.ok) toast(r.msg || '保存失败，请重试', false);
    unlockConfig();
    refreshFull();
  }
  function schedulePowerSave(fromSwitch) {
    if (fromSwitch) schFromSwitch = true;
    lockConfig();
    clearTimeout(schSaveTimer);
    /* 0.0.7.7：拨开关是一次明确动作，立即提交；改时间（可能连续调）才防抖 250ms */
    schSaveTimer = setTimeout(applyPowerSchedule, fromSwitch ? 0 : 250);
  }
  $('#sch-enable').onchange = () => schedulePowerSave(true);
  $('#sch-shutdown').onchange = () => schedulePowerSave(false);
  $('#sch-boot').onchange = () => schedulePowerSave(false);

  /* ── 端口：操作上锁，保存按钮解锁 ── */
  /* 0.0.7.7：端口改动后按钮亮"未保存"小点；保存后不再盲等 6 秒跳转，
     而是每 0.5 秒探测新地址，应用真正起来才跳过去，期间按钮显示倒计时。 */
  const curPort = () => String(location.port || (location.protocol === 'https:' ? 443 : 80));
  const markPortDirty = () => {
    const v = String($('#port-v').value || '');
    $('#port-save').classList.toggle('is-dirty', !!v && v !== curPort());
  };
  $('#port-v').oninput = () => { lockConfig(); markPortDirty(); };
  $('#port-v').onchange = () => { lockConfig(); markPortDirty(); };
  $('#port-save').onclick = async () => {
    const btn = $('#port-save');
    const p = +$('#port-v').value;
    if (!Number.isInteger(p) || p < 1 || p > 65535) {
      toast('端口要是 1–65535 之间的整数', false);
      $('#port-v').focus();
      return;
    }
    const same = String(p) === curPort();
    if (!(await askConfirm(same ? '重启控制台应用？\n页面会短暂断开，约 5 秒后自动恢复。'
                                : '把访问端口改成 ' + p + ' 并重启应用？\n页面会自动跳到新地址。',
        { title: same ? '重启应用' : '修改访问端口', ok: same ? '重启' : '修改并重启' }))) return;
    toastBusy(same ? '正在重启应用…' : '正在切换访问端口…');
    const r = await api('/api/restart', { port: p }, );
    if (!r || !r.ok) {
      toast((r && r.msg) || '重启失败', false);
      return;
    }
    unlockConfig();
    const orig = btn.textContent;
    btn.disabled = true;
    const url = location.protocol + '//' + location.hostname + ':' + p + '/';
    const t0 = Date.now();
    toastBusy('应用重启中，好了会自动跳转…');
    await new Promise((res) => setTimeout(res, 2500));   /* 先等旧进程退出，免得探到它 */
    let up = false;
    while (Date.now() - t0 < 30000) {
      btn.textContent = '重启中 ' + Math.ceil((Date.now() - t0) / 1000) + 's';
      try {
        const x = await fetch(url + 'api/access/state', { cache: 'no-store', mode: same ? 'same-origin' : 'no-cors' });
        if (same ? x.ok : true) { up = true; break; }
      } catch (e) { /* 还没起来 */ }
      await new Promise((res) => setTimeout(res, 500));
    }
    btn.textContent = orig;
    btn.disabled = false;
    if (up) {
      toast(same ? '应用已重启' : '已切到端口 ' + p + '，正在跳转', true);
      setTimeout(() => { location.href = url; }, 400);
    } else {
      toast('30 秒内没等到应用起来，请手动打开 ' + url, false);
    }
  };

  // 应用更新：检查 GitHub 最新 Release / 下载并升级
  const updCheck = $('#upd-check');
  if (updCheck) updCheck.onclick = checkUpdate;
  const updGo = $('#upd-go');
  if (updGo) updGo.onclick = installUpdate;

  // 拖放上传
  const drop = $('#drop');
  ['dragenter', 'dragover'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.add('over');
  }));
  ['dragleave', 'drop'].forEach((ev) => drop.addEventListener(ev, (e) => {
    e.preventDefault(); drop.classList.remove('over');
  }));
  drop.addEventListener('drop', (e) => {
    const f = e.dataTransfer.files[0];
    if (f) upload(f);
  });
  $('#file').onchange = (e) => { if (e.target.files[0]) upload(e.target.files[0]); };

  // 脚本编辑弹窗
  document.querySelectorAll('#edit .cancel').forEach((b) => (b.onclick = closeEdit));
  const copyBtn = $('#edit-copy');
  $('#edit-ta').addEventListener('input', function () {
    var badge = $('#edit-dirty');
    if (badge) badge.hidden = $('#edit-ta').value === editOriginalContent;
  });
  if (copyBtn) copyBtn.onclick = async () => {
    const t = $('#edit-ta').value;
    try {
      await navigator.clipboard.writeText(t);
      toast('已复制脚本内容', true);
    } catch (e) {
      const tmp = document.createElement('textarea');
      tmp.value = t; tmp.style.position = 'fixed'; tmp.style.opacity = '0';
      document.body.appendChild(tmp); tmp.select();
      let ok = false;
      try { ok = document.execCommand('copy'); } catch (e2) { ok = false; }
      tmp.remove();
      toast(ok ? '已复制脚本内容' : '复制失败，请手动选择', ok);
    }
  };
  $('#edit-save').onclick = async () => {
    const name = $('#edit-name').dataset.name;
    const content = $('#edit-ta').value;
  if (!name) return closeEdit(true);
    toastBusy('正在保存脚本…');
    const r = await api('/api/script/save', { name, content });
    
    toast(r.ok ? '已保存 ' + name : (r.msg || '保存失败，请重试'), r.ok);
    if (r.ok) { closeEdit(true); if (r.scripts) renderScripts(r.scripts); refreshFull(); }
  };
  $('#edit').addEventListener('click', (e) => { if (e.target === $('#edit')) closeEdit(); });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      hideMenu();
      if ($('#edit').classList.contains('open')) closeEdit();
      var rc = $('#run-confirm');
      if (rc && !rc.hidden) $('#rc-cancel').click();
    }
    if ($('#edit').classList.contains('open') && e.key === 'Tab') trapDialogTab(e, $('#edit'));
  });

  /* ── 终端输入行：回车发送；Ctrl+C 中断脚本 ── */
  const ti = $('#term-input');
  if (ti) {
    ti.addEventListener('keydown', async (e) => {
      if (e.key === 'Enter') { e.preventDefault(); termSendLine(); }
      else if (e.ctrlKey && (e.key === 'c' || e.key === 'C')) {
        e.preventDefault();
        if (curJob) {
          try { await api('/api/script/write', { job: curJob, data: '\x03' }); } catch (err) {}
        }
      }
    });
  }
  const tk = $('#term-kill');
  if (tk) tk.onclick = async () => {
    if (!curJob) return;
    /* 0.0.7.43：补一句后果 —— 只说「强制结束？」用户不知道会丢什么 */
    if (!(await askConfirm('强制结束当前脚本？\n脚本会立刻停止，正在输出的日志可能停在半路。',
        { title: '强制结束脚本', ok: '强制结束', danger: true }))) return;
    toastBusy('正在终止脚本…');
    /* 0.0.7.7：按服务端真实结果提示。旧版不管成没成功都说"已终止"，
       而外来脚本的 kill 在服务端一直失败（NameError），脚本其实还在跑。 */
    const rk = await api('/api/script/kill', { job: curJob });
    if (!rk || !rk.ok) {
      toast((rk && rk.msg) || '终止失败，脚本仍在运行', false);
      return;
    }
    stopScriptPoll();
    curJob = null;
    appendLog('\r\n// 已强制终止\r\n');
    termSetRunning(false);
    toast('脚本已终止', true);
  };

  /* 0.0.4.2：清空终端窗口内容（只清屏，不动执行历史，也不打断正在跑的脚本）。 */
  const tclear = $('#term-clear');
  if (tclear) tclear.onclick = () => {
    const log = $('#log');
    if (log) log.textContent = '';
    toast('窗口内容已清空', true);
  };

  /* ── 回收站：装完自动收走的安装包在这里还原或删除 ── */
  bindTrash();
  loadTrash();
}

async function upload(file, force) {
  // 0.0.7.7：上传期间拖放区进入处理中（统一反馈层），文件名直接写进提示
  toastBusy('正在上传 ' + file.name + '…');
  const drop = $('#drop');
  // .run 含二进制负载，必须原样上传（不能用 file.text()，会损坏）
  const r = await fbRun(drop, () => fetch('/api/script/upload?name=' + encodeURIComponent(file.name)
                        + (force ? '&force=1' : ''), {
    method: 'POST',
    headers: { 'X-S2-Request': '1' },
    body: file,
  }).then((x) => x.json()).catch(() => ({ ok: false, msg: '上传失败：连不上设备' })));
  if (r && r.access_required) { location.replace('/login'); return; }
  const fi = $('#file'); if (fi) fi.value = '';   /* 同一个文件再选一次也能触发 */
  // 拖入时服务端先比版本：不是更新的版本就先问一句，用户认了才带 force=1 重传
  if (!r.ok && r.code === 'ver_not_newer') {
    if (!(await askConfirm(r.msg, { title: '版本不是更新', ok: '仍然上传' }))) { toast('已取消上传', 'info'); return; }
    return upload(file, true);
  }
  toast(r.msg || (r.ok ? '上传完成' : '上传失败'), r.ok);
  if (r.ok && r.scripts) renderScripts(r.scripts);
}

async function refresh() {
  try {
    const r = await api('/api/sensor');
    if (r.data) {
      lastSensorOkAt = Date.now();
      sensorUnavailable = false;
      renderLive(r.data);
      paintHealth(svcStat.bad + modStat.bad);
      paintStatusStrip();
      syncUptime(r.data);            /* 每拍校一次开机时长：设备重启后 uptime 会突然变小 */
      renderInfo(r.data);            /* 0.0.2.8 系统信息卡随 2 秒轮询刷新（增量更新，无闪动） */
      S2Live.emit(r.data);           /* 统一时钟：所有申请过跟随的卡片都在这一拍刷新 */
    } else {
      markSensorUnavailable(r.msg || '传感器数据暂不可用');
    }
  } catch (e) {
    /* 别再像以前那样静默吞掉：渲染异常会让半个面板停在旧帧，日志必须留痕 */
    if (window.console) console.warn('[refresh]', e);
    markSensorUnavailable('设备连接中断，正在重试');
    if (location.protocol === 'file:' && !window.__demoRendered) {
      window.__demoRendered = true;
      renderLive(DEMO_DATA);
    }
  }
}
function markSensorUnavailable(reason) {
  sensorUnavailable = true;
  var el = $('#health-chip');
  if (el) {
    el.textContent = lastSensorOkAt ? '连接中断 · 数据已过期' : '设备暂不可用 · 正在重试';
    el.className = 'pill warnp';
    el.title = (reason || '传感器数据不可用') + (lastSensorOkAt ? '；最后成功更新 ' + new Date(lastSensorOkAt).toLocaleTimeString() : '');
  }
  paintStatusStrip();
}

/* 全量刷新：仅页面加载和手动刷新按钮使用，不走定时器。
   用户正在操作配置控件时跳过 config 渲染，防止覆盖正在编辑的值。 */
/* 设备信息卡：只用 /api/state 里现成的字段，不新增后端接口 */
function infoRows(d) {
  /* 0.0.4.6：运行时长直接复用 fmtUptime，按「天/小时/分」显示，
     与顶栏同源（每秒自增、重启自动校正），不再单独按小时拼字符串。 */
  var up = parseFloat(String(d.uptime == null ? '' : d.uptime));
  var upTxt = isFinite(up) && up > 0 ? fmtUptime(up) : '—';
  /* 0.0.4.7：运行时长已按要求从系统信息卡移除，顶栏仍实时显示。
     upTxt 变量保留仅为 0.0.4.6 历史断言兼容（fmtUptime 同源口径），不再进入展示列表。 */
  var net = d.net_link || {};
  var kern = String(d.kernel || d.release || '—');
  /* 0.0.7.30：只留主版本号（"6.1.0-fnos" → "6.1.0"）。发行版后缀在 7 列宽的
     格子里会把值挤到省略号，而 -fnos 这类后缀对判断内核版本没有增量信息。 */
  var kernShort = kern === '—' ? kern : (kern.match(/^\d+\.\d+(?:\.\d+)?/) || [kern])[0];
  /* 后端 hdd_pwr 可能是 active/idle/standby/sleeping/unknown；只认这批枚举，
     其余一律显示「—」，不再把英文原值漏到界面上。 */
  /* 0.0.7.28 后续调整：硬盘行本身承载电源状态 —— 休眠时显示「休眠」，
     否则显示块数；不再单独占一个「电源」格子。 */
  var hddSleep = d.hdd_pwr === 'standby' || d.hdd_pwr === 'sleeping';
  return [
    /* 0.0.4.7：删除运行时长（顶栏已有），首项通栏作强调块。
       0.0.7.28：删除「CPU 温度」「硬盘温度」——顶部四仪表盘已有同源读数，
       同屏重复显示占掉两个格子；温度改在 CPU 行的指标行里就近展示。
       0.0.7.30：按设计稿调整 —— 首项由「主机名」改为「主机型号」（硬件出厂
       标识，不随用户改名而变），硬盘只留块数不再罗列槽位，
       去掉「风扇」（风扇卡里已有完整读数），新增「端口」。
       0.0.7.28 后续调整：「电源」行整体删除；休眠状态并入硬盘行显示。
       0.0.7.31：新增「系统版本」（发行版版本号，如 fnOS 的 "0.9.2"），
       与「内核」并排 —— 两者同属版本信息，放一起便于对照（内核升级与
       系统升级是两件事，分开显示才能分辨问题出在哪一层）。
       0.0.7.31：新增「启动时间」，放在最后并做通栏页脚 —— 它是时间点，
       与上面 8 项「当前状态」性质不同；通栏也放得下完整日期，双列会截断。
       0.0.7.31 二次调整：首块重做为「设备标识区」——「主机型号」改叫
       「设备型号」，并新增「设备名称」（hostname）。型号是硬件出厂标识，
       名称是用户/系统给设备起的名字，两者不再用一个字段互相兜底。
       0.0.7.28 后续调整：设备名称与设备型号恢复为上下两行，各自独立一行；
       两者样式一致、无边框填色、无多余符号。 */
    ['设备名称', d.hostname || '—', '设备'],
    ['设备型号', d.host_model || '—'],
    /* 0.0.7.38：用户要求把 CPU 型号与内存容量补回卡片。这两项是「硬件规格」，
       与「设备」（整机出厂标识）、「系统与内核」（软件版本）性质都不同，
       单独成组才不会被当成又一条灰字。字段全部来自 /api/state 现有载荷，
       不新增后端接口。 */
    ['CPU 型号', cpuModelName(d.cpu && d.cpu.model), '硬件规格'],
    ['内存大小', memSizeText(d)],
    ['系统版本', d.sys_version || '—', '系统与内核'],
    /* 0.0.7.28 后续：标签按用户要求写全 —— 「内核」→「内核版本」、「架构」→「系统架构」，
       避免「架构」被误读成 CPU 架构（ARM64 / x86_64 都可能，含义模糊）。 */
    ['内核版本', kernShort],
    /* 0.0.2.8 架构只用后端真机采集值；不再拿 navigator.platform 兜底
       （那是浏览器/客户端平台，真机上会误报成浏览器所在系统而非设备架构） */
    ['系统架构', d.arch || '—'],
    ['运行身份', d.root ? 'root' : (d.uid != null ? 'uid ' + d.uid : '普通权限')],
    ['网络', net.up === true ? '已连接' : (net.up === false ? '未连接' : '—'), '运行状态'],
    ['硬盘', hddSleep ? '休眠' : diskCount(d.disks) + ' 块'],
    ['端口', d.port || '—'],
    ['启动时间', d.boot_time || '—'],
  ];
}
/* 卡片窄，频率用 1.8G / 800M 这种短写法；GHz 保留一位小数 */
function hwFreq(mhz) {
  if (mhz == null || !isFinite(mhz) || mhz <= 0) return '—';
  return mhz >= 1000 ? (mhz / 1000).toFixed(1) + 'G' : Math.round(mhz) + 'M';
}
/* CPU 型号（0.0.7.38）：x86 的 "Intel(R) Core(TM) i5-8500 CPU @ 3.00GHz"
   在 15 列宽的卡片里会挤满整行。商标符和 "CPU @ xGHz" 是冗余噪音
   （频率已由顶部「CPU 占用」仪表的副标题承担），这里清掉；
   ARM 的 "RK3588" / "Mali-G610 MP4" 不含这些片段，原样保留。 */
function cpuModelName(model) {
  var n = String(model == null ? '' : model).trim();
  n = n.replace(/\((?:R|TM|C)\)/gi, ' ')
       .replace(/\s*CPU\s*@[^,]*$/i, ' ')
       .replace(/\s+/g, ' ')
       .trim();
  return n || '—';
}
/* 内存大小（0.0.7.38）：只给总容量。占用率在顶部「内存占用」仪表盘已有，
   卡内再写一遍会与仪表盘读数打架，所以这里只回答「多大」。 */
function memSizeText(d) {
  var t = parseFloat(d && d.mem_total);
  return (isFinite(t) && t > 0) ? t.toFixed(1) + ' GB' : '—';
}
/* 首次构建走 innerHTML，后端字符串（尤其 hostname 用户可自行设置）必须转义，
   否则形如 <b>...</b> 的设备名会被当成标签执行。轮询刷新走 textContent，安全。 */
function escHtml(v) {
  return String(v == null ? '' : v).replace(/[&<>"']/g, function (c) {
    return {'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c];
  });
}

/* 0.0.7.28 后续：分组分层 + 交互增强。
   首次全量构建，后续 2 秒轮询只改文本/class/title，避免重建 DOM 打断选中。

   0.0.7.39：整卡改用 6 列基础栅格，跨度和「信息类型」绑定：
     系统属性（版本/内核/架构/身份）→ span 3，一行两项
     运行状态（网络/硬盘/端口）    → span 2，一行三项，收成一条状态带
   身份块、规格行、页脚由 CSS 直接按类名通栏，这里只负责打类名。
   不再用 nth-child 定位：增删行时跨度会跟着内容走，不会错位。 */
function infoCellClass(i, rows) {
  var cls = 'info-cell';
  var label = rows[i][0];
  if (i === 0) cls += ' cell-dev-name';
  if (i === 1) cls += ' cell-dev-model';
  if (i === rows.length - 1) cls += ' cell-foot';
  if (label === '系统版本' || label === '内核版本'
    || label === '系统架构' || label === '运行身份') cls += ' cell-sys';
  if (label === '网络' || label === '硬盘' || label === '端口') cls += ' cell-status';
  if (label === '硬盘') cls += ' cell-hdd';
  /* 0.0.7.38：CPU 型号 / 内存大小是「硬件规格」，与系统版本同属参数类。
     0.0.7.39 取消它们的独立底色块，只留类名做排版微调（等宽数字）。 */
  if (label === 'CPU 型号') cls += ' cell-spec cell-spec-cpu';
  if (label === '内存大小') cls += ' cell-spec cell-spec-mem';
  return cls;
}
function infoValueClass(label, value) {
  if (label === '网络' && value === '已连接') return ' st-ok';
  if (label === '网络' && value === '未连接') return ' st-bad';
  if (label === '硬盘' && value === '休眠') return ' st-idle';
  if (label === '端口' && value !== '—') return ' st-link';
  return '';
}
function infoFullClass(label, value) {
  /* 0.0.7.47：设备名称 / 设备型号 / CPU 型号回归纯文字。
     它们曾经是「可复制值」，带手型光标和悬停描边（用户看着像一个长条输入框），
     还有「点击可复制」的说明与复制成功 toast。用户要的就是正常显示文字，
     需要时自行选中复制即可，不再给交互暗示。 */
  return 'v' + infoValueClass(label, value);
}
function infoWantsTitle(label) {
  /* 这三项是短标识，完整显示时不需要悬停气泡；其余长文本保留 title 便于查看。 */
  return label !== '设备名称' && label !== '设备型号' && label !== 'CPU 型号';
}
function bindInfoActions(box) {
  if (box.dataset.bound) return;
  box.dataset.bound = '1';
  box.addEventListener('click', function (e) {
    var p = e.target.closest ? e.target.closest('.v.st-link') : null;
    if (p) {
      var t = document.getElementById('card-port');
      if (t) t.scrollIntoView({block: 'center', behavior: 'smooth'});
    }
  });
}

/* 硬盘行：两个小图标表示最多两块盘；有盘绿色、空位灰色。
   休眠语义仍由 infoRows() 的「休眠」文本承载，这里只在图标后补一个小标记。

   0.0.7.31：图标改成拟物风格——金属机身（上亮下暗的渐变 + 内描边）、
   顶盖中央的主轴电机圆盘（径向高光 + 主轴圈 + 轴心）、下沿前脸的分缝与
   指示灯（带柔光），以及一层极淡的落影。尺寸 17×12 → 22×15.5。

   渐变 id 按状态固定（hdd-on / hdd-off），不用自增序号：renderInfo 是靠
   innerHTML 字符串比较来判断要不要重绘的，id 每次变化会让比较永远为真，
   每 2 秒轮询都白白重排一次。同状态的两个图标共用一个渐变定义，颜色完全
   相同，重复 id 不会串色；「有盘/无盘」两个状态 id 不同，所以不会互相覆盖。 */
var HDD_ICON_HTML = {};
function hddIcon(on) {
  var key = on ? 'on' : 'off';
  if (HDD_ICON_HTML[key]) return HDD_ICON_HTML[key];
  var uid = 'hdd-' + key;
  var html = '<svg class="hdd-ico' + (on ? '' : ' off') + '" viewBox="0 0 22 15.5" aria-hidden="true">'
    + '<defs>'
    + '<linearGradient id="' + uid + '-b" x1="0" y1="0" x2=".2" y2="1">'
    + '<stop offset="0" class="g0"></stop>'
    + '<stop offset=".45" class="g1"></stop>'
    + '<stop offset="1" class="g2"></stop>'
    + '</linearGradient>'
    + '<radialGradient id="' + uid + '-d" cx=".36" cy=".3" r=".85">'
    + '<stop offset="0" class="d0"></stop>'
    + '<stop offset=".6" class="d1"></stop>'
    + '<stop offset="1" class="d2"></stop>'
    + '</radialGradient>'
    + '</defs>'
    + '<rect class="shadow" x="1.2" y="1.8" width="19.6" height="13" rx="2.2"></rect>'
    + '<rect class="shell" x=".7" y=".7" width="20.6" height="13.6" rx="2.3" fill="url(#' + uid + '-b)"></rect>'
    + '<rect class="rim" x=".7" y=".7" width="20.6" height="13.6" rx="2.3"></rect>'
    + '<circle class="dome" cx="9" cy="6.4" r="4.8" fill="url(#' + uid + '-d)"></circle>'
    + '<circle class="hub" cx="9" cy="6.4" r="2.05"></circle>'
    + '<circle class="pin" cx="9" cy="6.4" r=".8"></circle>'
    + '<path class="shine" d="M1.7 1.5h5"></path>'
    + '<path class="bezel" d="M1 11.3h20"></path>'
    + '<circle class="glow" cx="17.9" cy="12.5" r="1.95"></circle>'
    + '<circle class="led" cx="17.9" cy="12.5" r="1.05"></circle>'
    + '</svg>';
  HDD_ICON_HTML[key] = html;
  return html;
}
function hddValueHtml(d) {
  var n = Math.max(0, Math.min(2, diskCount(d.disks) || 0));
  var sleeping = d.hdd_pwr === 'standby' || d.hdd_pwr === 'sleeping';
  return hddIcon(n > 0) + hddIcon(n > 1)
    + (sleeping ? '<span class="hdd-sleep">休眠</span>' : '');
}

function renderInfo(d) {
  if (!d) return;
  var box = document.getElementById('info-grid');
  if (!box) return;
  var rows = infoRows(d);
  bindInfoActions(box);
  var cells = box.querySelectorAll('.info-cell');
  if (cells.length === rows.length) {
    for (var i = 0; i < rows.length; i++) {
      var label = rows[i][0];
      var val = rows[i][1] || '—';
      cells[i].className = infoCellClass(i, rows);
      var vals = cells[i].querySelectorAll('.v');
      /* 四元组兼容：[k1,v1,k2,v2] 时遍历全部值；当前每行一项。 */
      for (var j = 0; j < vals.length; j++) {
        var v = vals[j];
        var text = rows[i][1 + j * 2] || '—';
        var cls = infoFullClass(label, text) + (label === '硬盘' ? ' hdd-value' : '');
        if (v.className !== cls) v.className = cls;
        if (infoWantsTitle(label)) {
          if (v.title !== String(text)) v.setAttribute('title', String(text));
        } else if (v.hasAttribute('title')) {
          v.removeAttribute('title');
        }
        if (label === '硬盘') {
          var hddHtml = hddValueHtml(d);
          if (v.innerHTML !== hddHtml) v.innerHTML = hddHtml;
        } else if (v.textContent !== String(text)) {
          v.textContent = text;
        }
      }
    }
    return;
  }
  box.innerHTML = rows.map(function (r, i) {
    var label = r[0];
    var value = r[1] || '—';
    /* 0.0.7.39：分组标题统一用 .info-group，不再给「系统与内核」单独挂专用类 ——
       那个类只是为了补偿规格卡的下边距，规格卡取消后四个分组标题的
       上下间距应当完全一致。 */
    var groupCls = r[2] ? 'info-group' : '';
    var group = r[2] ? '<div class="' + groupCls + '"><span>' + escHtml(r[2]) + '</span><i></i></div>' : '';
    var cls = infoFullClass(label, value) + (label === '硬盘' ? ' hdd-value' : '');
    var inner = label === '硬盘' ? hddValueHtml(d) : escHtml(value);
    return group + '<div class="' + infoCellClass(i, rows) + '" data-label="' + escHtml(label) + '">'
      + '<span class="k">' + escHtml(label) + '</span>'
      + '<span class="' + cls + '"'
      + (infoWantsTitle(label) ? ' title="' + escHtml(value) + '"' : '') + '>' + inner + '</span>'
      + '</div>';
  }).join('');
}

function syncAppVersion(v) {
  var el = document.getElementById('upd-ver');
  if (el && v && el.textContent !== String(v)) el.textContent = String(v);
}

/* ---------- 应用更新：手动检查 GitHub 最新 Release + 下载安装 ---------- */
var updLatest = null;
var updHideToken = 0;   // 每次检查递增，作废旧检查的提示自动清空定时器

/* 检查结果提示统一不常驻：4 秒后淡出清空文字，并收起「下载并升级」按钮。
   双重守卫：token 防连续两次检查文案相同时旧定时器误清新提示；
   textContent 守卫防期间别处改了文案。按钮仅在仍是「下载并升级」待点状态时才收起，
   用户已点升级（变成「升级中…」/隐藏）或失败流程接管时不动，避免干扰升级。 */
function hideUpdMsgLater(myToken, msg, go) {
  var text = msg.textContent;
  setTimeout(function () {
    if (myToken !== updHideToken || msg.textContent !== text) return;
    msg.textContent = ''; msg.className = 'upd-msg';
    if (go && !go.hidden && !go.disabled && go.textContent === '下载并升级') {
      go.hidden = true;
    }
  }, 4000);
}

async function checkUpdate() {
  var myToken = ++updHideToken;
  var btn = document.getElementById('upd-check');
  var msg = document.getElementById('upd-msg');
  var go = document.getElementById('upd-go');
  if (btn) { btn.disabled = true; btn.textContent = '检查中…'; }
  if (msg) { msg.className = 'upd-msg'; msg.textContent = '正在连接 GitHub 检查更新…'; }
  var r = await api('/api/update/check', {});
  if (btn) { btn.disabled = false; btn.textContent = '检查更新'; }
  if (!r || !r.ok) {
    updLatest = null;
    if (go) go.hidden = true;
    if (msg) {
      msg.className = 'upd-msg err'; msg.textContent = (r && r.msg) || '检查更新失败';
      hideUpdMsgLater(myToken, msg, go);
    }
    return;
  }
  if (r.newer) {
    updLatest = r;
    if (msg) {
      msg.className = 'upd-msg ok';
      msg.textContent = '发现新版本 v' + r.latest + '（当前 v' + r.current + '）';
      msg.title = r.notes || '';
      hideUpdMsgLater(myToken, msg, go);
    }
    if (go) { go.hidden = false; go.disabled = false; go.textContent = '下载并升级'; }
  } else {
    updLatest = null;
    if (go) go.hidden = true;
    if (msg) {
      msg.className = 'upd-msg ok';
      msg.textContent = '已是最新版本（v' + r.current + '）';
      hideUpdMsgLater(myToken, msg, go);
    }
  }
}

/* 升级后轮询安装日志，显示真实结果（不再一直停在「正在后台安装升级」的绿字）：
   - 安装命令成功时会把应用停掉再启动，期间接口断开或会话失效（401）都说明服务已重启；
   - 安装命令非 0 退出、或执行完版本没变，明确报错并把日志挂到 title；
   - 等待超时提示刷新页面或到应用中心检查。 */
async function watchUpdate() {
  var msg = document.getElementById('upd-msg');
  var go = document.getElementById('upd-go');
  var chk = document.getElementById('upd-check');
  var verEl0 = document.getElementById('upd-ver');
  var baseVer = verEl0 ? String(verEl0.textContent || '').trim() : '';
  function setMsg(cls, text, title) {
    if (!msg) return;
    msg.className = 'upd-msg' + (cls ? ' ' + cls : '');
    msg.textContent = text;
    if (title !== undefined) msg.title = title || '';
  }
  function fail(text, log) {
    setMsg('err', text, log || '');
    if (go) { go.hidden = false; go.disabled = false; }
    if (chk) chk.disabled = false;
    toast(text, false);
  }
  /* 真机 install-local 升级实测约 1 分钟（停止→卸载→安装→启动），慢盘更久；留 5 分钟。 */
  var deadline = Date.now() + 300000;
  var sawDown = false;
  var donePolls = 0;
  while (Date.now() < deadline) {
    await new Promise(function (r) { setTimeout(r, 1000); });
    var resp = null, data = null;
    try { resp = await fetch('/api/update/log', { cache: 'no-store' }); } catch (e) { resp = null; }
    if (!resp) {
      sawDown = true;
      setMsg('', '应用正在重启，等待重新连接…');
      continue;
    }
    if (resp.status === 401 || resp.status === 403) {
      /* 会话表在内存里，重启后失效 → 新版本已接管服务 */
      setMsg('ok', '升级完成，应用已重启，正在刷新…');
      setTimeout(function () { location.reload(); }, 1200);
      return;
    }
    try { data = await resp.json(); } catch (e) { data = null; }
    if (!data || !data.ok) continue;
    if (!data.done) {
      setMsg('', sawDown ? '应用正在重启，等待重新连接…' : '正在安装升级（停止旧版→安装→启动，约需 1–2 分钟）…');
      continue;
    }
    if (data.rolled_back) {
      if (data.rollback_running === false) {
        fail('升级失败，已回滚到旧版但未能确认应用启动：' + (data.rollback_msg || '请到应用中心检查状态'), data.log);
      } else {
        fail('升级失败，已自动回滚到旧版：' + (data.rollback_msg || '已恢复并重启'), data.log);
      }
      return;
    }
    if (data.install_rc !== 0) {
      fail('升级失败：' + (data.error || ('安装命令退出码 ' + data.install_rc)) + '，请查看安装日志或到应用中心手动安装', data.log);
      return;
    }
    if (data.start_rc !== null && data.start_rc !== undefined && data.start_rc !== 0) {
      fail('升级已安装但应用启动失败（退出码 ' + data.start_rc + '），请到应用中心手动启动', data.log);
      return;
    }
    donePolls++;
    setMsg('', '安装完成，正在重启应用…');
    var verEl = document.getElementById('upd-ver');
    if (!sawDown && donePolls >= 4 && verEl && baseVer && String(verEl.textContent).trim() === baseVer) {
      fail('安装命令已执行但版本仍是 v' + baseVer + '，应用可能未被替换；请查看安装日志或到应用中心手动安装', data.log);
      return;
    }
  }
  fail('升级等待超时：请刷新页面查看版本，或到应用中心检查应用状态');
}

async function installUpdate() {
  if (!updLatest) return;
  // 用户一旦点击「下载并升级」，立即作废结果提示的 4 秒清空定时器：
  // 按钮与文字保持显示，交给下面的升级流程接管，直到升级结束（刷新页面）。
  updHideToken++;
  if (!(await askConfirm(
      '升级到 v' + updLatest.latest + '？\n将下载升级包并调用 fnOS 应用中心安装（会先停止并卸载旧版再装新版，配置会保留），约需 1–2 分钟，完成后页面自动刷新。',
      { title: '应用升级', ok: '下载并升级' }))) return;
  var go = document.getElementById('upd-go');
  var msg = document.getElementById('upd-msg');
  var chk = document.getElementById('upd-check');
  if (go) { go.disabled = true; go.textContent = '升级中…'; }
  if (chk) chk.disabled = true;
  if (msg) { msg.className = 'upd-msg'; msg.textContent = '正在下载升级包并校验…'; msg.title = ''; }
  var r = await api('/api/update/install', {});
  if (go) { go.textContent = '下载并升级'; }
  if (r && r.ok) {
    if (go) { go.hidden = true; }
    if (msg) { msg.className = 'upd-msg'; msg.textContent = r.msg || '已开始安装升级'; }
    toast(r.msg || '已开始安装升级', true);
    watchUpdate();
    return;
  }
  if (go) go.disabled = false;
  if (chk) chk.disabled = false;
  if (msg) { msg.className = 'upd-msg err'; msg.textContent = (r && r.msg) || '升级失败'; }
  toast((r && r.msg) || '升级失败', false);
}

var fullRefreshBusy = false;
var fullRefreshPending = false;
async function refreshFull() {
  if (fullRefreshBusy) { fullRefreshPending = true; return; }
  fullRefreshBusy = true;
  try {
    await refreshFullOnce();
  } finally {
    fullRefreshBusy = false;
    if (fullRefreshPending) {
      fullRefreshPending = false;
      setTimeout(function () { refreshFull(); }, 0);
    }
  }
}
async function refreshFullOnce() {
  try {
    const r = await api('/api/state');
    if (r.data) {
      renderLive(r.data);
      syncUptime(r.data);
      S2Live.emit(r.data);
      if (!interactLock) renderConfig(r.data);
      renderScripts(r.data.scripts || []);
      renderPatches(r.data.patches || [], r.data.patch_warnings || [], r.data.heal_record);
      updateModuleRows(r.data.patches || []);
      renderInfo(r.data);
      syncAppVersion(r.data.app_version);
    } else toast(r.msg || '读取状态失败，请重试', false);
  } catch (e) {
    if (window.console) console.warn('[refreshFull]', e);
    if (location.protocol === 'file:' && !window.__demoRendered) {
      window.__demoRendered = true;
      renderLive(DEMO_DATA);
      renderConfig(DEMO_DATA);
      renderScripts(DEMO_DATA.scripts || []);
      renderPatches(DEMO_DATA.patches || [], [], DEMO_DATA.heal_record);
      updateModuleRows(DEMO_DATA.patches || []);
      renderInfo(DEMO_DATA);
    }
  }
}

/* ---------- 统一刷新时钟（S2Live） ----------
   主程序每 2 秒取一次 /api/sensor，取到后 renderLive 并广播这一帧。
   卡片要跟主面板同帧刷新，就在 card.js 里写：
       window.S2Live.add(function (data, api) { ... }, 2);   // data = 这一帧的实时载荷
   第二个参数是"每几秒调一次"，内部按主循环间隔（2 秒）对齐取整，
   所以 2 / 4 / 6 / 8 秒都落在同一拍上，不会出现"同框不同步"。
   传 0 或省略 = 每一拍都调。主程序不提供这个对象时（例如单独跑卡片夹具），
   卡片自己退回 setInterval 即可。 */
const S2Live = (function () {
  const STEP = 2000;                 /* 主循环间隔：改动这里等于改动全站实时节奏 */
  const subs = [];
  let count = 0;
  const api = {
    step: STEP,
    ts: 0,
    count: 0,
    last: null,
    /* 申请跟随。返回退订函数。一进门先按现有最后一帧回填一次，卡片不必等下一拍。 */
    add(fn, every) {
      if (typeof fn !== 'function') return function () {};
      const sec = (every === 0 || every === undefined) ? 0 : Number(every) || STEP / 1000;
      const period = sec <= 0 ? 0 : Math.max(STEP, Math.round((sec * 1000) / STEP) * STEP);
      const sub = { fn: fn, period: period, acc: 0 };
      subs.push(sub);
      if (api.last) { try { fn(api.last, api); } catch (e) { if (window.console) console.warn('[S2Live]', e); } }
      return function () {
        const i = subs.indexOf(sub);
        if (i >= 0) subs.splice(i, 1);
      };
    },
    emit(data) {
      count += 1;
      api.count = count;
      api.last = data || null;
      api.ts = Date.now();
      const wake = subs.slice();
      for (let i = 0; i < wake.length; i++) {
        const s = wake[i];
        s.acc += 1;
        if (s.period && s.acc * STEP < s.period) continue;
        s.acc = 0;
        try { s.fn(api.last, api); } catch (e) { if (window.console) console.warn('[S2Live]', e); }
      }
      try { document.dispatchEvent(new CustomEvent('s2live', { detail: { data: api.last, ts: api.ts } })); } catch (e) { /* 老浏览器忽略 */ }
    },
  };
  window.S2Live = api;
  return api;
})();

/* 本地预览演示数据（仅 file:// 协议下使用） */
const DEMO_DATA = {
  cpu_temp: 56, hdd_max_temp: 43, fan_level: 45, fan_mode: 'auto', disks: 'sda=43',
  duty_source: 'curve', mem_pct: 47, mem_used: 7.6, mem_total: 16.2, uptime: 93600,
  kernel: '6.1.0-fnos', arch: 'x86_64', sys_version: 'fnOS 0.9.2', boot_time: '2026-12-02 08:12',
  /* 0.0.7.28 演示数据：本地 file:// 打开时用，取值与上面 arch 保持同一平台。
     0.0.7.30 去掉 gpu（该块已按设计稿移除），补 host_model。 */
  cpu: { model: 'Intel N100', cores: 4, cur_mhz: 1700, max_mhz: 3400, usage: 12, load: 0.42 },
  host_model: 'Wocyber S2',
  root: true, port: 18899, hostname: 'fnOS-S2',
  services: {
    's2hw-daemon': 'active', 's2-power-schedule': 'inactive',
  },
  net_link: { deployed: true, up: true, iface: 'eth0' },
  conf: {
    led_override: { power: 'auto', sata: 'auto' },
    fan: { TEMP_PROFILE: 'quiet',
           HDD_T1: 45, HDD_T2: 50, HDD_T3: 55, HDD_T4: 60, HDD_D2: 30, HDD_D3: 70,
           CPU_T1: 60, CPU_T2: 65, CPU_T3: 72, CPU_T4: 80, CPU_D2: 30, CPU_D3: 70 },
    beep: { beep_ms: DEFAULT_BEEP_MS, BEEP_PROMPT: 1 },
    power_schedule: { enabled: '0', shutdown_time: '', boot_time: '', rtc_wake: 1 },
  },
  scripts: [
    { name: '00-硬件自检.sh', builtin: true },
    { name: '10-收集诊断信息.sh', builtin: true },
    { name: '20-开关机声光特效.sh', builtin: true },
    { name: 'S2自愈包-1.1.17-r10.run', builtin: false, local_ver: '1.1.17' },
  ],
  patches: [
    {
      id: 'usb_compat', title: 'USB 兼容', code: 'USB',
      desc: '禁用 USB UAS（回退 BOT），修复硬盘盒掉盘与启动慢。',
      enabled: true, services: { 'usb-uas-fix': 'done', 'usb-uas-reload': 'active' },
      status: { deployed: true, text: 'quirks 全局回退 BOT\n静态固化已写入 /etc/modprobe.d/s2-uas-static.conf' },
    },
    {
      id: 'sata_compat', title: 'SATA 兼容', code: 'SATA',
      desc: '禁用 SATA ALPM，修复磁盘掉盘。',
      enabled: false, services: {},
      status: { deployed: false, text: '未部署' },
    },
  ],
  heal_record: { name: 'S2自愈包-1.1.17-r10.run', present: true, installed: true, version: '1.1.17' },
};

/* ---------- 开机已运行时间（原来的“当前时间”） ----------
   服务端每帧带 /proc/uptime 的秒数；本地每秒自己往上推，
   不必额外发请求。uptime 突然比上次小 = 设备重启了，直接以新值为准。 */
const S2UP = { base: null, at: 0 };

function fmtUptime(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + '秒';
  if (sec < 3600) return Math.floor(sec / 60) + '分' + String(sec % 60).padStart(2, '0') + '秒';
  if (sec < 86400) {
    return Math.floor(sec / 3600) + '小时' + String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + '分';
  }
  return Math.floor(sec / 86400) + '天' +
    String(Math.floor((sec % 86400) / 3600)).padStart(2, '0') + '小时' +
    String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + '分';
}

/* 0.0.1.9 手机端顶栏运行时长紧凑格式（桌面端仍用 fmtUptime 原文，零改动）。
   无冒号，保持与 fmtUptime 相同的「天/小时/分」语义。 */
function fmtUptimeCompact(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + '秒';
  if (sec < 3600) return Math.floor(sec / 60) + '分';
  if (sec < 86400) return Math.floor(sec / 3600) + '小时' + String(Math.floor((sec % 3600) / 60)).padStart(2, '0') + '分';
  return Math.floor(sec / 86400) + '天' + String(Math.floor((sec % 86400) / 3600)).padStart(2, '0') + '时';
}

function paintUptime() {
  const el = $('#b-uptime');
  if (!el) return;
  if (S2UP.base == null) { el.textContent = '已运行 —'; return; }
  const sec = S2UP.base + (Date.now() - S2UP.at) / 1000;
  const full = fmtUptime(sec);
  const narrow = window.matchMedia && window.matchMedia('(max-width:620px)').matches;
  el.textContent = narrow ? ('已运行 ' + fmtUptimeCompact(sec)) : ('已运行 ' + full);
  el.title = '开机已运行 ' + full + '（' + Math.floor(sec) + ' 秒）';
}

/* 用服务端这一帧的 uptime 校正本地基准；没有该字段（旧服务端/夹具）就不动 */
function syncUptime(d) {
  const v = parseFloat(String((d && d.uptime) == null ? '' : (d && d.uptime)));
  if (!isFinite(v) || v <= 0) return;
  const shown = S2UP.base == null ? null : S2UP.base + (Date.now() - S2UP.at) / 1000;
  /* 想后退超过 5 秒只能是重启，其余情况按“服务端更准”直接对齐 */
  if (shown != null && v < shown - 5) S2UP.at = Date.now();
  S2UP.base = v;
  if (shown == null || v < shown - 5 || Math.abs(v - shown) > 30) S2UP.at = Date.now();
  paintUptime();
}

function startUptime() {
  paintUptime();
  S2TickHub.add(paintUptime);
}

/* ---------- 新 UI：顶部时钟 + 导航分段 ---------- */
function initChrome() {
  var clock = document.getElementById('b-now');
  if (clock) {
    var tick = function () {
      var d = new Date();
      var p = function (n) { return (n < 10 ? '0' : '') + n; };
      clock.textContent = d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate())
        + ' ' + p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
      if (typeof paintStripClock === 'function') paintStripClock();
    };
    S2TickHub.add(tick);
  }
  /* 仓库风格：顶栏三视图切换（概览 / 控制 / 脚本） */
  var navItems = Array.prototype.slice.call(document.querySelectorAll('.nav-item[data-view]'));
  var views = Array.prototype.slice.call(document.querySelectorAll('.view'));
  var currentView = 'overview';
  navItems.forEach(function (n) {
    n.addEventListener('click', function () {
      var target = n.getAttribute('data-view');
      if (!target) return;
      var entering = target !== currentView;
      currentView = target;
      navItems.forEach(function (x) {
        if (x.getAttribute('data-view') === target) x.setAttribute('aria-current', 'page');
        else x.removeAttribute('aria-current');
      });
      views.forEach(function (v) { v.classList.toggle('is-active', v.getAttribute('data-view') === target); });
      window.scrollTo(0, 0);
      if (target === 'overview' && entering) {
        requestAnimationFrame(replayGaugeBoot);
        requestAnimationFrame(function () { drawChart(true); });
      }
    });
  });
}

/* ================= 风扇温控（对齐 fnOS-S2hwd 仓库 UI） =================
   正面：档位（静音/性能/自定义）+ 大转速 + 触发来源 + 叶轮 + 转速条 +
         两路温度/锚点/需求转速 + 手动转速占位（当前守护自动调速，禁用）
   背面：四锚点温控曲线（静音/性能一键生效，自定义改表保存）
   注意：wocyber 后端 set_fan 只写 tempProfile + 锚点，不支持直接 fan_test/pwm 写。
        「全速测试 5 秒」通过临时写入一条极低起转温度、转速拉满的曲线让守护把风扇拉到 100%，
        5 秒后自动写回原曲线；不新增后端接口。手动转速行已按需求移除。 */
var FAN_PRESET = {
  quiet: {
    hdd: { t1: 42, t2: 48, t3: 52, t4: 55, d1: 30, d2: 30, d3: 70, d4: 100 },
    cpu: { t1: 60, t2: 65, t3: 72, t4: 80, d1: 30, d2: 30, d3: 70, d4: 100 }
  },
  performance: {
    hdd: { t1: 40, t2: 45, t3: 50, t4: 55, d1: 30, d2: 50, d3: 85, d4: 100 },
    cpu: { t1: 60, t2: 65, t3: 75, t4: 80, d1: 30, d2: 60, d3: 85, d4: 100 }
  }
};
var PROFILE_CN = { quiet: '静音', performance: '性能', custom: '自定义' };
var FAN_KEYS = ['t1', 't2', 't3', 't4', 'd1', 'd2', 'd3', 'd4'];
var fanCurve = JSON.parse(JSON.stringify(FAN_PRESET.quiet));
var fanProfile = 'quiet';
var curveDirty = false;

/* 与固件同一条算式：四锚点线性插值，整数取 Math.round。 */
function fanCurveDuty(t, a) {
  if (t === null || t === undefined) return null;
  if (t < a.t1) return 0;
  if (t >= a.t4) return a.d4;
  function lerp(x, x0, x1, y0, y1) {
    return x1 === x0 ? y1 : Math.round(y0 + ((x - x0) * (y1 - y0)) / (x1 - x0));
  }
  if (t < a.t2) return lerp(t, a.t1, a.t2, a.d1, a.d2);
  if (t < a.t3) return lerp(t, a.t2, a.t3, a.d2, a.d3);
  return lerp(t, a.t3, a.t4, a.d3, a.d4);
}

var fanEls = null;
function fanCacheEls() {
  if (fanEls) return fanEls;
  fanEls = {
    card: document.getElementById('ov-fan'),
    front: document.querySelector('#ov-fan .flip-front'),
    back: document.querySelector('#ov-fan .flip-back'),
    svg: document.getElementById('ov-fan-svg'),
    fill: document.getElementById('ov-fan-fill'),
    duty: document.getElementById('ov-fan-duty'),
    src: document.getElementById('ov-fan-source'),
    mode: document.getElementById('ov-fan-mode'),
    rows: {
      cpu: { row: document.querySelector('.fan-row[data-src="cpu"]'), t: document.getElementById('ov-fan-cpu-t'), a: document.getElementById('ov-fan-cpu-a'), d: document.getElementById('ov-fan-cpu-d') },
      hdd: { row: document.querySelector('.fan-row[data-src="hdd"]'), t: document.getElementById('ov-fan-hdd-t'), a: document.getElementById('ov-fan-hdd-a'), d: document.getElementById('ov-fan-hdd-d') }
    },
    /* 0.0.3.3：原扩展卡 fan-curve 的后端采集三态并入内置卡 */
    ctrl: document.getElementById('ov-fan-ctrl'),
    tsrc: document.getElementById('ov-fan-tsrc'),
    hpwr: document.getElementById('ov-fan-hpwr')
  };
  return fanEls;
}

/* 0.0.3.3：后端采集三态翻译表，口径与原扩展卡 card.js 的 TX_* 完全一致。
   ctrl-src=温控来源（占空比谁给的）；temp-src=取温通道（硬盘温度从哪读）；
   hdd-pwr=硬盘电源状态（休眠时温度显示 —，因为压根没读）。 */
var FAN_TX_CTRL = { 'curve': '应用曲线', 'thermal': '温度过高全速', 'manual': '手动设置', 'kernel': '系统接管', 'service': '原生服务', 'engine': '内嵌引擎', 'none': '未接管', 'external': '外部控制', 'default': '驱动自带', 'hold:default-fail': '保持上次' };
var FAN_TX_TEMP = { 'hwmon': '系统传感器', 'smartctl': '活动盘 SMART', 'cached': '休眠盘缓存', 'asleep': '休眠无缓存', 'none': '读不到' };
var FAN_TX_PWR = { 'active': '运行中', 'idle': '空闲', 'standby': '已休眠', 'sleeping': '已休眠', 'unknown': '未知' };
function fanTxSet(el, table, val, muteWhenIdle) {
  if (!el) return;
  var raw = (val === undefined || val === null) ? '' : String(val).trim();
  el.textContent = raw ? (table[raw] || raw) : '—';
  var mute = muteWhenIdle && raw && (raw === 'standby' || raw === 'sleeping' || raw === 'unknown' || raw === 'none');
  el.classList.toggle('mute', !!mute);
}

/* 触发来源文案：与仓库 fanSourceText 一致，字段用 wocyber 的 duty_source/fan_mode。 */
function fanSourceText(d, cpu, hdd) {
  var duty = gNum(d.fan_duty != null ? d.fan_duty : d.fan_level);
  if (d.fan_mode === 'protect') return '保护全速';
  if (d.fan_mode === 'test') return '全速测试中';
  if (d.fan_mode === 'manual') {
    return '手动调速' + (duty !== null && duty > 0 ? ' · 温度偏高，按曲线提速' : '');
  }
  if (cpu === null && hdd === null) return '等待采样';
  var cpuD = fanCurveDuty(cpu, fanCurve.cpu) || 0;
  var hddD = fanCurveDuty(hdd, fanCurve.hdd) || 0;
  if (!cpuD && !hddD) {
    if (duty > 0) {
      var src = d.duty_source;
      if (src === 'thermal') return '系统温控接管';
      if (src === 'engine') return '内嵌引擎接管';
      if (src === 'default') return '系统默认转速';
      if (src === 'curve') return '降温回差 · 保持起转转速';
      return '温控曲线微调中';
    }
    return '未达起转温度';
  }
  var by = cpuD >= hddD ? 'CPU' : '硬盘';
  var tv = cpuD >= hddD ? cpu : hdd;
  return by + ' ' + Math.round(tv) + '℃ 触发';
}

/* 每帧渲染（renderLive 调用），d = /api/sensor 载荷。 */
function renderFanCard(d) {
  var e = fanCacheEls();
  if (!e.card || !e.svg) return;
  var duty = gNum(d.fan_duty != null ? d.fan_duty : d.fan_level);
  var cpu = gNum(d.cpu_temp);
  var hdd = gNum(d.hdd_max_temp);

  e.duty.textContent = duty === null ? '--' : duty;
  e.fill.style.width = (duty || 0) + '%';
  e.src.textContent = fanSourceText(d, cpu, hdd);

  // 0.0.3.3：原扩展卡的后端采集三态并入内置卡，同一帧 /api/sensor 数据驱动。
  // 字段口径：duty_source=温控来源、fan_source=取温通道、hdd_pwr=硬盘状态。
  fanTxSet(e.ctrl, FAN_TX_CTRL, d.duty_source, false);
  fanTxSet(e.tsrc, FAN_TX_TEMP, d.fan_source, false);
  fanTxSet(e.hpwr, FAN_TX_PWR, d.hdd_pwr, true);

  // 叶轮周期随转速：30%→2.2s，100%→0.75s，线性；0 停转
  var spin = (duty > 0 ? Math.max(0.75, 2.2 - ((duty - 30) / 70) * 1.45) : 2.4).toFixed(2) + 's';
  if (e.svg.dataset.spin !== spin) { e.svg.dataset.spin = spin; e.svg.style.setProperty('--spin', spin); }
  e.svg.classList.toggle('still', !duty);

  // 转速三档着色：停转灰 / <60 绿 / 60-89 橙 / >=90 红
  var lvl = !duty ? '' : duty >= 90 ? 'lv-hi' : duty >= 60 ? 'lv-mid' : 'lv-lo';
  if (e.front.dataset.lv !== lvl) {
    e.front.classList.remove('lv-lo', 'lv-mid', 'lv-hi');
    if (lvl) e.front.classList.add(lvl);
    e.front.dataset.lv = lvl;
    e.svg.setAttribute('aria-label', !duty ? '风扇停转' : lvl === 'lv-hi' ? '风扇全速' : lvl === 'lv-mid' ? '风扇中速' : '风扇低速');
  }

  // 两路：当前温度 / 四锚点 / 按曲线算出的需求转速，标出主导的一路
  var need = {};
  ['cpu', 'hdd'].forEach(function (k) {
    var r = e.rows[k], t = k === 'cpu' ? cpu : hdd, a = fanCurve[k];
    need[k] = fanCurveDuty(t, a);
    r.t.textContent = t === null ? '--' : Math.round(t) + '℃';
    r.a.textContent = a.t1 + ' / ' + a.t2 + ' / ' + a.t3 + ' / ' + a.t4 + '℃';
    r.a.title = '四锚点对应转速 ' + a.d1 + ' / ' + a.d2 + ' / ' + a.d3 + ' / ' + a.d4 + '%';
    r.d.textContent = need[k] === null ? '无读数' : need[k] === 0 ? '未达起转' : '需 ' + need[k] + '%';
  });
  var lead = (need.cpu === null && need.hdd === null) ? '' : ((need.cpu || 0) >= (need.hdd || 0) ? 'cpu' : 'hdd');
  ['cpu', 'hdd'].forEach(function (k) {
    e.rows[k].row.classList.toggle('is-lead', k === lead && need[k] > 0);
  });
}

/* 表格 -> fanCurve（校验与后端 op_set_fan 一致）。 */
function readCurveInputs() {
  var next = { hdd: {}, cpu: {} };
  document.querySelectorAll('.curve tr[data-curve]').forEach(function (tr) {
    var k = tr.getAttribute('data-curve');
    tr.querySelectorAll('input').forEach(function (inp) {
      next[k][inp.getAttribute('data-k')] = parseInt(inp.value, 10);
    });
  });
  var bad = [];
  function chk(label, a, tMin, tMax) {
    FAN_KEYS.forEach(function (f) { if (!Number.isInteger(a[f])) bad.push(label + ' 有空值或非整数'); });
    if (bad.length) return;
    if (a.t1 < tMin) bad.push(label + ' 起转点不能低于 ' + tMin + '℃');
    if (a.t2 <= a.t1) bad.push(label + ' 第二点必须大于起转点');
    if (a.t3 <= a.t2) bad.push(label + ' 第三点必须大于第二点');
    if (a.t4 <= a.t3 || a.t4 > tMax) bad.push(label + ' 全速点必须大于第三点且 ≤ ' + tMax + '℃');
    if (a.d1 < 30 || a.d1 > 100) bad.push(label + ' 起转转速须在 30–100%');
    if (a.d2 < a.d1) bad.push(label + ' 第二点转速不能低于起转转速');
    if (a.d3 < a.d2) bad.push(label + ' 第三点转速不能低于第二点');
    if (a.d4 < a.d3 || a.d4 > 100) bad.push(label + ' 全速点转速必须 ≥ 第三点且 ≤ 100%');
  }
  chk('硬盘', next.hdd, 30, 55);
  chk('CPU', next.cpu, 40, 80);
  return { curve: next, err: bad[0] || '' };
}

function renderCurveInputs() {
  document.querySelectorAll('.curve tr[data-curve]').forEach(function (tr) {
    var a = fanCurve[tr.getAttribute('data-curve')];
    tr.querySelectorAll('input').forEach(function (inp) {
      inp.value = a[inp.getAttribute('data-k')];
    });
  });
  renderFanCard(S2_LAST_SENSOR);
}

function setFanProfile(p) {
  fanProfile = p;
  var mode = document.getElementById('ov-fan-mode');
  if (!mode) return;
  Array.prototype.slice.call(mode.children).forEach(function (b) {
    b.setAttribute('aria-pressed', String(b.getAttribute('data-profile') === p));
  });
}

function flipFan(back) {
  var e = fanCacheEls();
  if (!e.card) return;
  e.card.classList.toggle('is-back', back);
}

function initFanControls() {
  var e = fanCacheEls();
  var mode = document.getElementById('ov-fan-mode');
  var errBox = document.getElementById('curve-err');
  if (!e.card || !mode) return;

  /* 0.0.7.7：曲线有未保存改动时「保存并生效」亮小点 */
  function markCurveDirty() {
    var sb = document.getElementById('curve-save');
    if (sb) { sb.classList.toggle('is-dirty', !!curveDirty); sb.title = curveDirty ? '曲线已改动，还没写入设备' : ''; }
  }
  // 手动滑块 / 自动按钮：wocyber 守护自动调速，无 fan_manual 接口 —— 保留仓库 UI 但禁用
  var slider = document.getElementById('fan-slider');
  var autoBtn = document.getElementById('fan-auto');
  if (slider) { slider.disabled = true; slider.title = '守护进程自动调速，暂不支持手动'; }
  if (autoBtn) { autoBtn.disabled = true; autoBtn.classList.add('is-auto'); }

  // 档位切换：静音/性能立刻写盘生效，自定义翻到背面
  mode.addEventListener('click', async function (ev) {
    var b = ev.target.closest('button');
    if (!b) return;
    var p = b.getAttribute('data-profile');
    if (p === 'custom') {
      flipFan(true);
      setFanProfile(fanProfile);   // 自定义只是翻面查看，设备仍跑原档位
      return;
    }
    if (p === fanProfile && !curveDirty) {
      toast('风扇已经是' + PROFILE_CN[p] + '曲线', 'info');
      return;
    }
    var prevProfile = fanProfile, prevCurve = JSON.parse(JSON.stringify(fanCurve));
    fanCurve = JSON.parse(JSON.stringify(FAN_PRESET[p]));
    renderCurveInputs();
    if (errBox) errBox.hidden = true;
    setFanProfile(p);
    toastBusy('正在切换风扇曲线…');
    var r = await hw('set_fan', { tempProfile: p, hdd: fanCurve.hdd, cpu: fanCurve.cpu }, true);
    if (r.ok) { curveDirty = false; markCurveDirty(); toast('风扇已切到' + PROFILE_CN[p] + '曲线', true); }
    else {
      /* 失败：档位和曲线都退回，界面不显示一个设备并没在跑的档位 */
      fanCurve = prevCurve; renderCurveInputs(); setFanProfile(prevProfile);
      toast(r.msg || '切换失败，请重试', false);
    }
  });

  // 返回正面
  var backBtn = document.getElementById('curve-back');
  if (backBtn) backBtn.addEventListener('click', function () {
    flipFan(false);
    if (curveDirty) toast('曲线改动还没保存，翻回背面点「保存并生效」才会写入设备', 'info');
  });

  // 全速测试 5 秒：临时写入"极低起转温度 + 转速拉满"的曲线让守护拉满风扇，随后自动恢复原曲线。
  // 后端无独立 pwm/fan_test 接口，故复用 set_fan 通道，不新增后端能力。
  var testBtn = document.getElementById('fan-fulltest');
  var FAN_FULL_CURVE = {
    hdd: { t1: 30, t2: 31, t3: 32, t4: 33, d1: 30, d2: 100, d3: 100, d4: 100 },
    cpu: { t1: 40, t2: 41, t3: 42, t4: 43, d1: 30, d2: 100, d3: 100, d4: 100 }
  };
  var fanTesting = false;
  if (testBtn) testBtn.addEventListener('click', async function () {
    if (fanTesting) return;
    fanTesting = true;
    var snapshotCurve = JSON.parse(JSON.stringify(fanCurve));
    var snapshotProfile = fanProfile;
    var originalLabel = testBtn.textContent;
    var restoreTimer = null, tickTimer = null;
    var restoreDone = false;
    async function restoreFan(silent) {
      if (restoreDone) return;
      restoreDone = true;
      // 0.0.3.1：测试正常结束时也要摘掉后台监听，避免反复测试累积 listener
      if (onHide) document.removeEventListener('visibilitychange', onHide);
      if (restoreTimer) clearTimeout(restoreTimer);
      if (tickTimer) clearInterval(tickTimer);
      var res = await hw('set_fan', { tempProfile: snapshotProfile, hdd: snapshotCurve.hdd, cpu: snapshotCurve.cpu }, true);
      fanCurve = snapshotCurve; fanProfile = snapshotProfile; curveDirty = false;
      setFanProfile(snapshotProfile); renderCurveInputs();
      testBtn.disabled = false; testBtn.textContent = originalLabel;
      testBtn.classList.remove('testing');
      fanTesting = false;
      if (!silent) toast(res.ok ? '全速测试结束，已恢复' : '测试结束，恢复失败请手动保存', res.ok);
    }
    testBtn.disabled = true;
    testBtn.classList.add('testing');
    toastBusy('正在启动风扇全速测试…');
    var res = await hw('set_fan', { tempProfile: 'custom', hdd: FAN_FULL_CURVE.hdd, cpu: FAN_FULL_CURVE.cpu }, true);
    if (!res.ok) {
      fanTesting = false; testBtn.disabled = false; testBtn.classList.remove('testing');
      toast(res.msg || '无法全速测试', false);
      return;
    }
    toast('风扇全速 5 秒', true);
    var left = 5;
    testBtn.textContent = '全速测试 ' + left + ' 秒';
    tickTimer = setInterval(function () {
      left--;
      if (left > 0) testBtn.textContent = '全速测试 ' + left + ' 秒';
    }, 1000);
    restoreTimer = setTimeout(function () { restoreFan(false); }, 5200);
    // 页面切到后台/关闭时确保恢复
    var onHide = function () { if (document.hidden) restoreFan(true); };
    document.addEventListener('visibilitychange', onHide, { once: true });
  });

  // 手改任一可编辑锚点 -> 落到自定义
  document.querySelectorAll('.curve input').forEach(function (inp) {
    inp.addEventListener('input', function () {
      var r = readCurveInputs();
      if (r.err) { if (errBox) { errBox.textContent = r.err; errBox.hidden = false; } return; }
      if (errBox) errBox.hidden = true;
      fanCurve = r.curve;
      curveDirty = true;
      markCurveDirty();
      setFanProfile('custom');
      renderFanCard(S2_LAST_SENSOR);
    });
  });

  // 恢复默认（静音曲线，仅填表，不落盘）
  var resetBtn = document.getElementById('curve-reset');
  if (resetBtn) resetBtn.addEventListener('click', function () {
    fanCurve = JSON.parse(JSON.stringify(FAN_PRESET.quiet));
    setFanProfile('quiet');
    renderCurveInputs();
    if (errBox) errBox.hidden = true;
    curveDirty = true;
    markCurveDirty();
    toast('已填回出厂曲线，点「保存并生效」才会写入设备', 'info');
  });

  // 保存并生效
  var saveBtn = document.getElementById('curve-save');
  if (saveBtn) saveBtn.addEventListener('click', async function () {
    var r = readCurveInputs();
    if (r.err) { if (errBox) { errBox.textContent = r.err; errBox.hidden = false; } toast(r.err, false); return; }
    fanCurve = r.curve;
    toastBusy('正在保存风扇曲线…');
    var res = await hw('set_fan', { tempProfile: fanProfile, hdd: fanCurve.hdd, cpu: fanCurve.cpu }, true);
    if (res.ok) { curveDirty = false; markCurveDirty(); toast('风扇曲线已保存并生效', true); flipFan(false); }
    else toast(res.msg || '保存失败，请重试', false);
  });

  setFanProfile(fanProfile);
  renderCurveInputs();
  flipFan(false);
}


/* ---------- 主题三态按钮：跟随系统 → 日间 → 夜间 → 跟随 ---------- */
function initThemeBtn() {
  const btn = $('#btn-theme');
  const icon = $('#theme-icon');
  if (!btn || !window.S2Theme) return;
  const LABEL = { auto: '跟随', light: '日间', dark: '夜间' };
  const NEXT = { auto: 'light', light: 'dark', dark: 'auto' };
  const ICON = { auto: 'i-auto', light: 'i-sun', dark: 'i-moon' };
  const paint = () => {
    const m = S2Theme.get() || 'auto';
    if (icon) icon.innerHTML = '<use href="#' + (ICON[m] || 'i-auto') + '"/>';
    btn.title = '主题：跟随系统 → 日间 → 夜间（当前「' + (LABEL[m] || '跟随') + '」）';
    btn.setAttribute('aria-label', '主题 ' + (LABEL[m] || '跟随'));
    btn.classList.toggle('on', m !== 'auto');
  };
  btn.addEventListener('click', () => {
    const m = NEXT[S2Theme.get()] || 'light';
    S2Theme.set(m);
    paint();
    toast('主题已切换为「' + LABEL[m] + '」' + (m === 'auto' ? '，跟随系统深浅色' : ''), true);
  });
  paint();
}

/* ---------- 总览大卡片：双击收起 / 展开温度圆环 ----------
   手机上三层同心环很占高度，收起后趋势图和下面的卡片能一屏看到。
   口径：双击卡片（触屏双击也算）切换；0.0.4.3 起不再飘任何「双击展开」提示，
   卡头保持干净；状态存 localStorage，重进页面还是上次那个样子。 */
const OVW_RING_KEY = 's2ovwRing';
let ovwRingOn = true;
let ovwRingLock = 0;   // 触屏双击已经切过一次时，压住随后补发的 dblclick

function paintOvwRing(on) {
  ovwRingOn = !!on;
  const card = $('#card-status');
  if (card) card.classList.toggle('ring-off', !ovwRingOn);
  try { localStorage.setItem(OVW_RING_KEY, ovwRingOn ? '1' : '0'); } catch (e) { /* 隐私模式下存不了就只影响下次进来 */ }
}

function toggleOvwRing() {
  const now = Date.now();
  if (now < ovwRingLock) return;   // 同一次双击的第二条通路，忽略
  ovwRingLock = now + 420;
  paintOvwRing(!ovwRingOn);
  try {
    const sel = window.getSelection && window.getSelection();
    if (sel && sel.removeAllRanges) sel.removeAllRanges();   // 双击会顺手选中标题文字，擦掉
  } catch (e) { /* 老环境没有 getSelection，忽略 */ }
}

function initOvwRing() {
  const card = $('#card-status');
  if (!card) return;
  let saved = null;
  try { saved = localStorage.getItem(OVW_RING_KEY); } catch (e) { saved = null; }
  paintOvwRing(saved === '0' ? false : true);

  /* 卡片里真能点的控件不该被双击吞掉，其余地方（含圆环本体）都算切换区 */
  const isCtrl = (t) => !!(t && t.closest && t.closest('input,select,textarea,button,a,label,[contenteditable]'));

  card.addEventListener('dblclick', (e) => {
    if (isCtrl(e.target)) return;
    toggleOvwRing();
  });

  /* 触屏：部分运行环境不派发 dblclick，这里自己认 320ms 内的第二下，
     并要求两次都是「短按不拖动」，避免滚动时误触。 */
  let lastTap = 0, lastX = 0, lastY = 0;
  let downX = 0, downY = 0, downT = 0, moved = false;
  card.addEventListener('pointerdown', (e) => {
    if (e.pointerType !== 'touch') return;
    downX = e.clientX; downY = e.clientY; downT = Date.now(); moved = false;
  });
  card.addEventListener('pointermove', (e) => {
    if (e.pointerType !== 'touch') return;
    if (Math.abs(e.clientX - downX) > 12 || Math.abs(e.clientY - downY) > 12) moved = true;
  });
  card.addEventListener('pointerup', (e) => {
    if (e.pointerType !== 'touch') return;
    if (moved || Date.now() - downT > 260 || isCtrl(e.target)) { lastTap = 0; return; }
    const now = Date.now();
    if (now - lastTap < 320 && Math.abs(e.clientX - lastX) < 36 && Math.abs(e.clientY - lastY) < 36) {
      lastTap = 0;
      toggleOvwRing();
    } else {
      lastTap = now; lastX = e.clientX; lastY = e.clientY;
    }
  });
}

function paintSvcSum(badN, okN) {
  const el = $('#svc-sum');
  if (!el) return;
  // 异常时提供可点行动入口，定位到第一条异常服务或模块
  el.textContent = badN ? badN + ' 项待处理 →' : '所有服务运行正常';
  el.classList.toggle('bad', !!badN);
  el.classList.toggle('actionable', !!badN);
  el.setAttribute('role', badN ? 'button' : '');
  el.tabIndex = badN ? 0 : -1;
  el.title = badN ? badN + ' 项异常，点击定位问题' : okN + ' 项服务运行正常';
}

function bindSvcSummary() {
  const sumEl = $('#svc-sum');
  if (!sumEl) return;
  const jumpBad = () => {
    const badRow = document.querySelector('#s-services span.off');
    if (badRow) badRow.scrollIntoView({
      block: 'center',
      behavior: window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 'auto' : 'smooth'
    });
  };
  sumEl.addEventListener('click', () => {
    if (sumEl.classList.contains('actionable')) jumpBad();
  });
  sumEl.addEventListener('keydown', (e) => {
    if (sumEl.classList.contains('actionable') && (e.key === 'Enter' || e.key === ' ')) {
      e.preventDefault();
      jumpBad();
    }
  });
}

/* 首屏状态、待办和摘要共用传感器/服务告警来源；缺失值保持未知，不折算成 0。 */
function currentAttentionItems() {
  var items = attentionItems.slice();
  var d = S2_LAST_SENSOR || {};
  var cpu = parseTemp(d.cpu_temp), hdd = parseTemp(d.hdd_max_temp);
  if (sensorUnavailable) items.push('设备连接：传感器数据不可用或已过期');
  else {
    if (lastSensorOkAt && cpu === null) items.push('CPU 温度数据不可用');
    else if (cpu >= 70) items.push('CPU 温度 ' + cpu + '℃（≥70℃）');
    if (lastSensorOkAt && hdd === null) items.push('硬盘温度数据不可用');
    else if (hdd >= 50) items.push('硬盘温度 ' + hdd + '℃（≥50℃）');
  }
  return items;
}
function parseTemp(value) {
  if (value === null || value === undefined || String(value).trim() === '') return null;
  var n = Number(value);
  return Number.isFinite(n) ? n : null;
}
function paintHealth(badN) {
  const el = $('#health-chip');
  if (!el) return;
  if (sensorUnavailable) { markSensorUnavailable('传感器数据不可用或已过期'); return; }
  const d = S2_LAST_SENSOR || {};
  const cpu = parseTemp(d.cpu_temp), hdd = parseTemp(d.hdd_max_temp);
  if (!lastSensorOkAt) {
    el.textContent = '正在读取设备状态…';
    el.className = 'pill warnp';
    el.title = '等待首次传感器数据';
    return;
  }
  const missing = cpu === null || hdd === null;
  const list = currentAttentionItems();
  const total = list.length;
  el.textContent = total ? (missing ? '状态不完整 · ' + total + ' 项' : '需关注 · ' + total + ' 项') : '运行正常';
  el.className = 'pill ' + (total || missing ? 'warnp' : 'okp');
  el.title = list.join('\n');
}


/* ==================== v1.4.88 IA1/I1/IA2/I2/I3/I4/M1 新特性 ==================== */
/* ---- IA1/I1 概览|硬件控制 双模式 ---- */
var OVW_MODE_KEY = 'S2_OVW_MODE';
function setOvwMode(mode) {
  var view = document.querySelector('.view[data-view="overview"]');
  var seg = $('#mode-seg');
  if (!view) return;
  if (mode !== 'brief' && mode !== 'ops') mode = 'brief';
  view.setAttribute('data-mode', mode);
  try { localStorage.setItem(OVW_MODE_KEY, mode); } catch (e) {}
  if (seg) seg.querySelectorAll('button').forEach(function (b) {
    b.setAttribute('aria-pressed', b.getAttribute('data-mode') === mode ? 'true' : 'false');
  });
  var hint = $('#mode-hint');
  if (hint) hint.textContent = mode === 'brief' ? '只看状态判断' : '展开全部设置卡';
  if (mode === 'brief' && chartVisible()) requestAnimationFrame(function () { drawChart(true); });
}
function initOvwMode() {
  var saved = 'brief';
  try { saved = localStorage.getItem(OVW_MODE_KEY) || 'brief'; } catch (e) {}
  setOvwMode(saved);
  var seg = $('#mode-seg');
  if (seg) seg.addEventListener('click', function (e) {
    var b = e.target.closest('button[data-mode]');
    if (b) setOvwMode(b.getAttribute('data-mode'));
  });
  var g = $('#todo-goto');
  if (g) g.addEventListener('click', function () { setOvwMode('ops'); toast('已切到硬件控制'); });
}

/* ---- IA2 状态摘要条 + IA1 待办聚合卡 ---- */
function paintStatusStrip() {
  var hist = [];
  try { hist = JSON.parse(localStorage.getItem(HIST_KEY) || '[]'); } catch (e) {}
  var today = new Date().toDateString();
  var ranToday = hist.filter(function (h) { return new Date(h.t).toDateString() === today; }).length;
  var ss1 = $('#ss-scripts'), ss3 = $('#ss-todo'), ss2 = $('#ss-last-script');
  if (ss1) ss1.textContent = '本浏览器今日脚本 ' + ranToday + ' 次';
  var items = currentAttentionItems();
  if (ss3) ss3.textContent = '当前 ' + items.length + ' 项待处理';
  if (ss2) {
    var last = hist.length ? new Date(hist[0].t) : null;
    ss2.textContent = last ? ('最近脚本 ' + last.getHours() + ':' + String(last.getMinutes()).padStart(2, '0')) : '本浏览器暂无脚本记录';
  }
  // 待办卡：只列真正需要关注的项，无待办则整卡隐藏
  var card = $('#todo-card'), list = $('#todo-list');
  if (card && list) {
    var items = currentAttentionItems();
    card.hidden = items.length === 0;
    if (items.length) {
      list.innerHTML = items.map(function (x) { return '<li><span>' + escHtml(x) + '</span></li>'; }).join('');
    }
  }
}
/* ---- I2 全局命令面板 Ctrl+K ---- */
/* 0.0.3.4：ic 一律用 S2_ICONS 里的语义名；原符号(◐░▤⌘▦)无对应 SVG，
   真机全部 fallback 成 file 图标（8条里4条显示成同一文档图标），与命令语义不符。 */
var CMDS = [
  /* 0.0.7.7：不再在请求发出前就宣布"已关灯"；结果提示由 set_led_override 的真实返回给出 */
  { k:'关灯', ic:'eye', sub:'电源灯', run:function(){ cmdSetLed('off'); } },
  { k:'开灯/恢复系统灯', ic:'restore', sub:'电源灯', run:function(){ cmdSetLed('restore'); } },
  { k:'风扇全速5秒', ic:'bolt', sub:'风扇', run:function(){ var b=$('#fan-fulltest'); if(b) b.click(); else toast('风扇卡不在当前视图，先切到「硬件控制」再试', 'info'); } },
  { k:'查看执行日志', ic:'view', sub:'日志', run:function(){ setOvwMode('ops'); var t=$('#card-term'); if(t) t.scrollIntoView({block:'center',behavior:(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches)?'auto':'smooth'}); } },
  { k:'切到脚本修复', ic:'file', sub:'脚本', run:function(){ setOvwMode('ops'); var t=$('#card-scripts'); if(t) t.scrollIntoView({block:'center',behavior:(window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches)?'auto':'smooth'}); } },
  { k:'试听提示音', ic:'sound', sub:'蜂鸣器', run:function(){ setOvwMode('ops'); var b=$('#b-test'); if(b) b.click(); } },
  { k:'概览模式', ic:'view', sub:'视图', run:function(){ setOvwMode('brief'); } },
  { k:'硬件控制', ic:'module', sub:'视图', run:function(){ setOvwMode('ops'); } }
];
function cmdSetLed(v) {
  var seg = document.querySelector('.ovr-seg[data-for="p-ovr"]');
  var b = seg && seg.querySelector('button[data-v="' + v + '"]');
  if (b) { fbMark(b); b.click(); return; }
  var sel = $('#p-ovr');
  if (sel && sel.value !== v) { sel.value = v; sel.dispatchEvent(new Event('change', { bubbles: true })); }
}
var cmdIdx = 0, cmdFiltered = [];
function renderCmdList(q) {
  var ul = $('.cmdk-list'); if (!ul) return;
  cmdFiltered = CMDS.filter(function (c) { return !q || c.k.indexOf(q) >= 0 || c.sub.indexOf(q) >= 0; });
  if (cmdIdx >= cmdFiltered.length) cmdIdx = 0;
  if (!cmdFiltered.length) {
    ul.innerHTML = '<li class="cmdk-empty" role="presentation">无匹配命令</li>';
    var emptyInput = $('#cmdk-in'); if (emptyInput) emptyInput.removeAttribute('aria-activedescendant');
    return;
  }
  ul.innerHTML = cmdFiltered.map(function (c, i) {
    return '<li id="cmdk-opt-' + i + '" role="option" data-i="' + i + '" aria-selected="' + (i === cmdIdx) + '"><span class="cmd-ic">' + UIcon(c.ic, 15) + '</span><span>' + escHtml(c.k) + '</span><span class="cmd-sub">' + escHtml(c.sub) + '</span></li>';
  }).join('');
  var inp = $('#cmdk-in');
  if (inp) inp.setAttribute('aria-activedescendant', 'cmdk-opt-' + cmdIdx);
}
function trapDialogTab(e, root) {
  if (e.key !== 'Tab' || !root) return;
  var nodes = Array.prototype.slice.call(root.querySelectorAll('button:not(:disabled), input:not(:disabled), textarea:not(:disabled), select:not(:disabled), [href], [tabindex]:not([tabindex="-1"])'))
    .filter(function (el) { return !el.hidden && el.getAttribute('aria-hidden') !== 'true' && el.getClientRects().length; });
  if (!nodes.length) { e.preventDefault(); return; }
  var first = nodes[0], last = nodes[nodes.length - 1];
  if (e.shiftKey && (document.activeElement === first || !root.contains(document.activeElement))) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && (document.activeElement === last || !root.contains(document.activeElement))) { e.preventDefault(); first.focus(); }
}
var cmdkPrevFocus = null;
function openCmdk() {
  var box = $('#cmdk'); if (!box) return;
  cmdkPrevFocus = document.activeElement;   // v1.4.91：记住入口，关闭后归还
  box.classList.add('on'); cmdIdx = 0; renderCmdList('');
  box.setAttribute('aria-hidden', 'false');
  var combo = $('#cmdk-in'); if (combo) combo.setAttribute('aria-expanded', 'true');
  var inp = $('#cmdk-in'); if (inp) { inp.value = ''; setTimeout(function () { inp.focus(); }, 0); }
}
function closeCmdk() {
  var box = $('#cmdk'); if (!box) return;
  box.classList.remove('on');
  box.setAttribute('aria-hidden', 'true');
  var combo = $('#cmdk-in'); if (combo) { combo.setAttribute('aria-expanded', 'false'); combo.removeAttribute('aria-activedescendant'); }
  if (cmdkPrevFocus && cmdkPrevFocus.focus) { try { cmdkPrevFocus.focus(); } catch (e) {} }
  cmdkPrevFocus = null;
}
function initCmdk() {
  if (!$('#cmdk')) return;
  document.addEventListener('keydown', function (e) {
    if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); openCmdk(); }
    else if (e.key === 'Escape') closeCmdk();
    if ($('#cmdk').classList.contains('on') && e.key === 'Tab') trapDialogTab(e, $('#cmdk'));
  });
  $('#cmdk').addEventListener('click', function (e) { if (e.target === this) closeCmdk(); });
  var inp = $('#cmdk-in');
  if (inp) inp.addEventListener('input', function () { cmdIdx = 0; renderCmdList(inp.value.trim()); });
  var ul = $('.cmdk-list');
  if (ul) {
    ul.addEventListener('click', function (e) {
      var li = e.target.closest('li[data-i]'); if (!li) return;
      var c = cmdFiltered[+li.getAttribute('data-i')]; if (!c) return;
      closeCmdk(); setTimeout(function () { c.run(); }, 0);
    });
    ul.addEventListener('mousemove', function (e) {
      var li = e.target.closest('li[data-i]'); if (!li) return;
      var i = +li.getAttribute('data-i'); if (i !== cmdIdx) { cmdIdx = i; renderCmdList((inp && inp.value.trim()) || ''); }
    });
  }
  inp && inp.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown') { e.preventDefault(); cmdIdx = Math.min(cmdIdx + 1, cmdFiltered.length - 1); renderCmdList(inp.value.trim()); }
    else if (e.key === 'ArrowUp') { e.preventDefault(); cmdIdx = Math.max(cmdIdx - 1, 0); renderCmdList(inp.value.trim()); }
    else if (e.key === 'Enter') { e.preventDefault(); var c = cmdFiltered[cmdIdx]; if (c) { closeCmdk(); setTimeout(function () { c.run(); }, 0); } }
  });
}

/* ---- I3 脚本执行历史（localStorage 最近 20 条） ---- */
var HIST_KEY = 'S2_SCRIPT_HISTORY';
function recordHistory(name, rc, lines) {
  var h = [];
  try { h = JSON.parse(localStorage.getItem(HIST_KEY) || '[]'); } catch (e) {}
  h.unshift({ t: Date.now(), name: name, rc: rc, lines: (lines || '').split(/\r?\n/).filter(Boolean).slice(-3) });
  h = h.slice(0, 20);
  try { localStorage.setItem(HIST_KEY, JSON.stringify(h)); } catch (e) {}
  renderHistory();
  if (typeof paintStatusStrip === 'function') paintStatusStrip((typeof svcStat !== 'undefined' ? svcStat.bad : 0) + (typeof modStat !== 'undefined' ? modStat.bad : 0));
}
function renderHistory() {
  var ul = $('#term-history'); if (!ul) return;
  var h = [];
  try { h = JSON.parse(localStorage.getItem(HIST_KEY) || '[]'); } catch (e) {}
  var cnt = $('#hist-count'); if (cnt) cnt.textContent = h.length ? '最近 ' + h.length + ' 条' : '0 条';
  /* 0.0.4.2：空历史不再显示占位行（截图蓝框内容）。历史空态原文案仅留作溯源：<li>暂无记录</li> */
  if (!h.length) { ul.innerHTML = ''; return; }
  ul.innerHTML = h.map(function (x) {
    var d = new Date(x.t), ok = x.rc === 0;
    var ts = d.getMonth() + 1 + '/' + d.getDate() + ' ' + d.getHours() + ':' + String(d.getMinutes()).padStart(2,'0');
    var detail = x.lines.map(escHtml).join(' · ') || '（无输出）';
    return '<li class="' + (ok ? 'ok' : 'fail') + '"><b>' + UIcon(ok ? 'check' : 'cross', 12) + '</b> ' + ts + ' ' + escHtml(x.name) +
      ' <span class="eh-acts">退出码 ' + x.rc + '</span><br><span class="eh-detail">' + detail + '</span></li>';
  }).join('');
}
/* 清空执行历史：本地记录，确认后清 localStorage 并重绘，不动实时终端。 */
async function clearHistory() {
  var h = [];
  try { h = JSON.parse(localStorage.getItem(HIST_KEY) || '[]'); } catch (e) {}
  if (!h.length) return toast('执行历史已经是空的', 'info');
  if (!(await askConfirm('清空全部执行历史？共 ' + h.length + ' 条，删除后无法恢复。',
      { title: '清空执行历史', ok: '清空', danger: true }))) return;
  try { localStorage.removeItem(HIST_KEY); } catch (e) {}
  renderHistory();
  toast('历史已清空', true);
}

function initHistory() {
  renderHistory();
  var clear = $('#hist-clear'); if (clear) clear.onclick = clearHistory;
  var seg = $('#term-tabs');
  if (seg) seg.addEventListener('click', function (e) {
    var b = e.target.closest('button[data-tab]'); if (!b) return;
    var live = b.getAttribute('data-tab') === 'live';
    seg.querySelectorAll('button').forEach(function (x) { x.setAttribute('aria-pressed', x === b ? 'true' : 'false'); });
    var card = $('#card-term');
    if (card) card.classList.toggle('show-history', !live);
    var hist = $('#term-history');
    if (hist) hist.classList.toggle('on', !live);
    if (!live) renderHistory();
  });
}

/* ---- I4 蜂鸣器试听即时反馈 ---- */
function patchBuzzerFeedback() {
  var b = $('#b-test'); if (!b || b.__patched) return; b.__patched = true;
  var orig = b.onclick;
  b.onclick = async function () {
    var wave = $('#b-wave');
    if (b.classList.contains('testing')) return;
    b.classList.remove('failed'); b.classList.add('testing'); b.textContent = '鸣叫中…';
    if (wave) { wave.classList.remove('play'); void wave.offsetWidth; wave.classList.add('play'); }
    try {
      if (orig) await orig.apply(this, arguments);
      setTimeout(function () { b.classList.remove('testing'); b.textContent = '试听'; }, 280);
    } catch (e) {
      b.classList.remove('testing'); b.classList.add('failed'); b.textContent = '试听失败';
      b.title = '试听失败：' + (e && e.message ? e.message : '未知错误');
      setTimeout(function () { b.classList.remove('failed'); b.textContent = '试听'; }, 1800);
    }
  };
}

/* ---- M1 摘要条时钟镜像 ---- */
function paintStripClock() {
  var clock = $('#b-now'), up = $('#b-uptime');
  var sc = $('#ss-clock'), su = $('#ss-uptime');
  if (sc && clock) sc.textContent = clock.textContent;
  if (su && up) su.textContent = up.textContent;
}

function initV1488Features() {
  initOvwMode();
  initCmdk();
  initHistory();
  patchBuzzerFeedback();
  paintStatusStrip((typeof svcStat !== 'undefined' ? svcStat.bad : 0) + (typeof modStat !== 'undefined' ? modStat.bad : 0));
  /* 0.0.3.1：paintStripClock 已由 initChrome 的 1 秒 tick 调用，去掉这里的重复定时器 */
  paintStripClock();
}

bind();
initThemeBtn();
initChrome();
bindSvcSummary();
restoreTrendCache();
seedPreviewTrend();
/* 刷新后缓存/预热已把历史点填回 TREND，但此刻还没有任何一次 drawChart 真正执行：
   紧随其后的 refreshFull → pushTrend 会因 lastSampleAt 刚被设成当前时刻而落在
   sampleGapMs 节流窗口内直接 return，还把 trendDirty 清成 false——于是「有数据
   却不画」，要等下一个 2 秒采样拍曲线才凭空出现（刷新瞬间看到空白卡）。
   对齐仓库 onViewShown / go('overview') 的做法：视图已就位后强制补画一帧，
   用 rAF 等布局量到真实宽高再画；隐藏/未就绪时 chartVisible 与 W/H 会自然兜底。 */
requestAnimationFrame(function () {
  requestAnimationFrame(function () {   // 双层 rAF：等首帧布局稳定（单层时高度可能还是 241 而非 347）
    if (chartVisible()) drawChart(true);
  });
});
initFanControls();
initOvwRing();
/* 首帧先取轻量传感器数据（/api/sensor），让温度/风扇/健康状态先出现；
   再异步取全量 /api/state 补齐配置、脚本与模块，避免重接口阻塞首帧可见数据。 */
refresh();
refreshFull();
initV1488Features();
startUptime();
/* 隐藏标签不轮询；请求慢于采样周期时跳过重叠调用，回到前台立即同步完整配置和传感器。 */
var sensorRefreshBusy = false;
var sensorRefreshTimer = 0;
var refreshSensorOnce = async function () {
  if (document.hidden || sensorRefreshBusy) return;
  sensorRefreshBusy = true;
  try { await refresh(); } finally { sensorRefreshBusy = false; }
};
var scheduleSensorRefresh = function () {
  if (sensorRefreshTimer) clearTimeout(sensorRefreshTimer);
  sensorRefreshTimer = 0;
  if (document.hidden) return;
  sensorRefreshTimer = setTimeout(async function () {
    sensorRefreshTimer = 0;
    await refreshSensorOnce();
    scheduleSensorRefresh();
  }, 2000);
};
document.addEventListener('visibilitychange', function () {
  if (document.hidden) {
    if (sensorRefreshTimer) clearTimeout(sensorRefreshTimer);
    sensorRefreshTimer = 0;
    return;
  }
  refreshFull();
  refreshSensorOnce();
  scheduleSensorRefresh();
});
window.addEventListener('focus', function () {
  if (!document.hidden) refreshFull();
});
scheduleSensorRefresh();

/* ================= 手机端分页：回到顶部 + 左右滑动切换（桌面端零改动） =================
   手机端「概览/脚本」是 radio + :has() 纯 CSS 切换，浏览器不会重置滚动位置：
   从概览底部切到脚本会停在脚本页底部，切回概览也停在中段。
   只在 ≤620px 监听 radio change 后 scrollTo(0,0)；首屏加载同样归零。

   0.0.4.5：部分手机 App 内置 WebView 不支持 CSS :has()，这里把 radio 状态
   同步到 .app 的 m-page-* class 作为兜底，CSS 侧用等价规则隐藏卡片。

   新增：左右滑动切换两页。手势只处理单指、横向占优的移动；纵向滚动不拦截
   （不调用 preventDefault），滑块/分段控件/按钮/导航/表格等横向交互区直接跳过。
   切换时仍写同一个 radio，因此 Tab 选中态与 :has()/class 两套分页规则同步。 */
(function initMobilePageTop() {
  var mq = window.matchMedia && window.matchMedia('(max-width:620px)');
  if (!mq) return;
  var app = document.querySelector('.app');
  if (!app) return;

  var ANIM_MS = 260;
  var animTimer = null;
  var swipe = null;

  function clearAnimation() {
    if (animTimer) { clearTimeout(animTimer); animTimer = null; }
    app.classList.remove('m-page-anim-next', 'm-page-anim-prev');
  }

  function animateSwitch(dir) {
    if (!mq.matches) return;
    var cls = dir === 'next' ? 'm-page-anim-next' : 'm-page-anim-prev';
    clearAnimation();
    void app.offsetWidth;  /* 强制回流，保证连续切换时动画重新播放 */
    app.classList.add(cls);
    animTimer = setTimeout(function () {
      app.classList.remove(cls);
      animTimer = null;
    }, ANIM_MS);
  }

  function toTop() {
    if (!mq.matches) return;
    requestAnimationFrame(function () { window.scrollTo(0, 0); });
  }

  function syncPageClass() {
    if (!mq.matches) return;
    var sc = document.getElementById('mp-script');
    var onScript = !!(sc && sc.checked);
    app.classList.toggle('m-page-script', onScript);
    app.classList.toggle('m-page-overview', !onScript);
  }

  function setPage(id, animate) {
    var target = document.getElementById(id);
    if (!mq.matches || !target || target.checked) return false;
    var dir = id === 'mp-script' ? 'next' : 'prev';
    target.checked = true;
    syncPageClass();
    toTop();
    if (animate) animateSwitch(dir);
    return true;
  }

  /* 这些区域自己处理横向交互或点击，手势直接跳过，避免抢滑块/段控/导航的操作。 */
  var NO_SWIPE_SEL = [
    'input', 'select', 'textarea', 'button', 'a', 'label',
    '[role="button"]', '[contenteditable="true"]',
    '.seg', '.ovr-seg', '.term-tabs', '.chart', '.tbl-wrap',
    '#m-tabbar', '#drop', '[data-no-page-swipe]'
  ].join(',');

  function swipeBlocked(target) {
    return !!(target && target.closest && target.closest(NO_SWIPE_SEL));
  }

  function findTouch(list, id) {
    for (var i = 0; i < list.length; i++) {
      if (list[i].identifier === id) return list[i];
    }
    return null;
  }

  function onTouchStart(e) {
    if (!mq.matches || e.touches.length !== 1) return;
    clearAnimation();
    var t = e.touches[0];
    if (swipeBlocked(e.target)) { swipe = null; return; }
    swipe = {
      id: t.identifier,
      x: t.clientX,
      y: t.clientY,
      at: Date.now(),
      decided: false,
      horizontal: false
    };
  }

  function onTouchMove(e) {
    if (!swipe || !mq.matches) return;
    var t = findTouch(e.touches, swipe.id);
    if (!t) return;
    var dx = t.clientX - swipe.x;
    var dy = t.clientY - swipe.y;
    var adx = Math.abs(dx);
    var ady = Math.abs(dy);
    if (!swipe.decided) {
      if (ady > 10 && ady > adx) { swipe.decided = true; swipe.horizontal = false; return; }
      if (adx > 10 && adx > ady) {
        swipe.decided = true;
        swipe.horizontal = true;
        app.classList.add('m-swipe-active');
      } else {
        return;
      }
    }
    if (!swipe.horizontal) return;
    var limit = Math.min(72, window.innerWidth * 0.16);
    var offset = Math.max(-limit, Math.min(limit, dx * 0.45));
    app.style.setProperty('--m-swipe-x', offset + 'px');
  }

  function finishSwipe() {
    swipe = null;
    app.classList.remove('m-swipe-active');
    app.style.removeProperty('--m-swipe-x');
  }

  function onTouchEnd(e) {
    if (!swipe) return;
    var s = swipe;
    finishSwipe();
    if (!mq.matches || !s.horizontal) return;
    var t = findTouch(e.changedTouches, s.id);
    if (!t) return;
    var dx = t.clientX - s.x;
    var dy = t.clientY - s.y;
    var dist = Math.abs(dx);
    var elapsed = Date.now() - s.at;
    var minDist = Math.min(90, window.innerWidth * 0.18);
    var flick = dist >= 42 && elapsed <= 350;
    if ((dist < minDist && !flick) || dist <= Math.abs(dy) * 1.2) return;
    setPage(dx < 0 ? 'mp-script' : 'mp-overview', true);
  }

  app.addEventListener('touchstart', onTouchStart, false);
  /* passive:true —— 本段不拦截默认滚动，让浏览器尽早开始滚，避免触摸延迟 */
  app.addEventListener('touchmove', onTouchMove, { passive: true });
  app.addEventListener('touchend', onTouchEnd, false);
  app.addEventListener('touchcancel', finishSwipe, false);

  Array.prototype.forEach.call(document.querySelectorAll('.m-page-radio'), function (r) {
    r.addEventListener('change', function () {
      toTop();
      syncPageClass();
      animateSwitch(r.id === 'mp-script' ? 'next' : 'prev');
    });
  });

  syncPageClass();
  setTimeout(syncPageClass, 300);
  // 双层 rAF 等首帧布局稳定；再补一次延时兜住异步渲染引起的 scroll anchoring
  requestAnimationFrame(function () { requestAnimationFrame(toTop); });
  setTimeout(toTop, 300);
})();

/* ================= 0.0.5.1 工具三卡等高（桌面端） =================
   脚本窗口 / 执行日志 / 自定义模块 在第 4 行并排，脚本窗口由内容自然撑高（约 568px），
   日志/模块卡因内部滚动被限高而偏矮。用 ResizeObserver 观察脚本卡高度，
   同步给另外两卡的 style.height，保证三卡始终等高；内部滚动仍由 flex 承载。
   手机端三卡在同页纵向排列，不做同步（避免不必要约束）。 */
(function syncToolCardsHeight() {
  var source = document.getElementById('card-scripts');
  var targets = ['card-term', 'card-patches'].map(function (id) { return document.getElementById(id); });
  if (!source || targets.some(function (e) { return !e; })) return;
  var apply = function () {
    // 0.0.7.44：回收站与提权确认卡改成翻面显示，卡片高度不再随开合变化，
    // 这里不需要再为「只加高脚本卡」让位，三卡始终按脚本卡高度等高。
    // 0.0.7.40：三卡等高只对桌面 60 列布局（≥1101）有意义。
    // 平板档（621–1100）是 auto-fit 两列，三卡会落到不同行；
    // 继续锁高会让 #card-patches 固定 538px，与同排 #card-info 底边差 90px+。
    var mq = window.matchMedia && window.matchMedia('(max-width:1100px)');
    if (mq && mq.matches) {
      targets.forEach(function (e) { e.style.height = ''; });
      return;
    }
    // 0.0.7.66：先清掉三卡的内联高度再量源卡高度。否则源卡被同排
    // #card-info 拉高（例如展开「说明」）时，目标卡会被锁在高位；说明收起后
    // 行高仍被目标卡的内联高度撑住，ResizeObserver 也不会再触发，三卡高度
    // 就再也降不回原值。清高后量到的是行自然高度，升、降都能正确同步。
    targets.forEach(function (e) { e.style.height = ''; });
    var h = Math.round(source.getBoundingClientRect().height);
    if (h > 0) targets.forEach(function (e) { e.style.height = h + 'px'; });
  };
  requestAnimationFrame(function () { requestAnimationFrame(apply); });
  setTimeout(apply, 300);
  window.addEventListener('resize', apply);
  /* details 的 toggle 事件不冒泡，用捕获阶段统一监听：任一「说明」展开或
     收起后重新量高，卡片被撑高后能自动恢复。 */
  document.addEventListener('toggle', function () {
    requestAnimationFrame(apply);
  }, true);
  if (window.ResizeObserver) {
    try { new ResizeObserver(apply).observe(source); } catch (e) { /* 老 WebView 降级 */ }
  }
})();

/* 0.0.7.66：点击「?」展开说明后，点页面其它任意位置即收起。
   点击说明自身（含文字）不关闭，点另一个「?」时先关掉已开的再切换新的。 */
(function closeHelpOnOutsideClick() {
  var SEL = 'details.help-fold, #card-term .run-note, #card-patches>details';
  document.addEventListener('click', function (e) {
    document.querySelectorAll(SEL).forEach(function (d) {
      if (d.open && !d.contains(e.target)) d.open = false;
    });
  });
})();

/* ================= 0.0.6.6 内部滚动边界桥接 =================
   CSS overscroll-behavior:auto 已恢复浏览器默认滚动链，但 fnOS WebView 在
   内部列表滚到顶/底时仍会吃掉同一次滚轮，需要再动一下鼠标才滚动页面。
   这里只在边界处把 wheel 增量转给页面；未到边界时完全交给原生滚动，
   不改变脚本窗口/执行日志/自定义模块的正常内部滚动手感。 */
(function bridgeInnerScrollToPage() {
  var selectors = [
    '#scripts',
    '#card-term .logbox',
    '#card-term .term-history',
    '#card-patches .patch-modules',
    '.term-log'
  ];
  selectors.forEach(function (sel) {
    document.querySelectorAll(sel).forEach(function (el) {
      el.addEventListener('wheel', function (e) {
        if (e.ctrlKey || e.deltaY === 0) return;
        var max = el.scrollHeight - el.clientHeight;
        if (max <= 1) return;
        var atTop = el.scrollTop <= 1;
        var atBottom = el.scrollTop >= max - 1;
        if (!((atTop && e.deltaY < 0) || (atBottom && e.deltaY > 0))) return;
        var before = window.scrollY || window.pageYOffset || 0;
        window.scrollBy(0, e.deltaY);
        var after = window.scrollY || window.pageYOffset || 0;
        if (after !== before) e.preventDefault();
      }, { passive: false });
    });
  });
})();

/* ================= 0.0.7.42 概览网格布局守卫 =================
   现象：概览页卡片偶发塌成几十像素宽的竖条，并出现横向滚动条。
   根因：外部来源（DevTools 的 Grid 编辑器、布局/调试类浏览器扩展、手动改 Styles）
   把 grid-template-columns / column-gap 等写进了 .grid 的 element.style。
   内联样式优先级高于样式表，样式表里写 !important 也挡不住「内联 + important」；
   而 repeat(60,minmax(0,1fr)) 配 16px 列间距时，59×16=944px 会吃掉全部可用宽度，
   每列被算成 0px，卡片随之塌陷。
   这里在启动时清一次，并在 style 被改动时持续清理，让页面自愈 ——
   列定义与间距只由样式表（含三档响应式断点）决定。
   注意：卡片自身的 grid-column / grid-row 内联定位是正常业务标记（HTML 自带），不清。 */
(function guardOverviewGrid() {
  var grid = document.querySelector('.view[data-view="overview"]>.grid');
  if (!grid) return;
  var PROPS = [
    'grid-template-columns', 'grid-template-rows', 'grid-template-areas', 'grid-template',
    'grid-auto-columns', 'grid-auto-rows', 'grid-auto-flow',
    'column-gap', 'row-gap', 'gap', 'grid-column-gap', 'grid-row-gap'
  ];
  function clean() {
    var st = grid.style;
    for (var i = 0; i < PROPS.length; i++) {
      if (st.getPropertyValue(PROPS[i])) st.removeProperty(PROPS[i]);
    }
  }
  clean();
  if (window.MutationObserver) {
    try {
      new MutationObserver(function (muts) {
        for (var i = 0; i < muts.length; i++) {
          if (muts[i].attributeName === 'style') { clean(); return; }
        }
      }).observe(grid, { attributes: true, attributeFilter: ['style'] });
    } catch (e) { /* 老 WebView 降级：至少启动时清过一次 */ }
  }
  // 断点切换、从后台恢复、打印前后等时机再兜一次
  window.addEventListener('resize', clean);
  document.addEventListener('visibilitychange', clean);
  window.addEventListener('beforeprint', clean);
})();
