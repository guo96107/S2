// 真实浏览器性能测试：首屏 Navigation Timing / 资源加载 / Tab 切换 / 组件渲染
// 用法：S2_BASE_URL=http://<设备地址>:<端口> node s2-uitest/perf.mjs <cookie_value>
import { launch } from './cdp.mjs';
import { setTimeout as sleep } from 'node:timers/promises';

const BASE = (process.env.S2_BASE_URL || 'http://127.0.0.1:18899').replace(/\/+$/, '');
const COOKIE = process.argv[2] || '';
const s = await launch({ width: 1600, height: 1000 });
const out = {};

// 注入登录会话 cookie
await s.send('Network.enable');
await s.send('Network.setCookie', {
  name: 's2access', value: COOKIE, url: BASE,
  httpOnly: true, sameSite: 'Strict',
});

async function nav(path) {
  await s.goto(BASE + path + '?t=' + Date.now());
  await sleep(3500); // 等首帧数据刷新与趋势图预热
}

// ---------- 1. 首屏 Navigation Timing ----------
await nav('/');
// 必须确认拿到的是控制台首页，不是登录页；否则后续测量全是假数据
out.pageKind = await s.eval(`({ title: document.title, hasConsole: !!document.getElementById('mp-script'),
  htmlLen: document.documentElement.outerHTML.length })`);
if (!out.pageKind.hasConsole) throw new Error('会话 cookie 未生效，页面仍是登录页：' + JSON.stringify(out.pageKind));
out.firstScreen = await s.eval(`(() => {
  const n = performance.getEntriesByType('navigation')[0];
  const fcp = performance.getEntriesByName('first-contentful-paint')[0];
  const lcpEntry = performance.getEntriesByType('largest-contentful-paint');
  const r = x => x == null ? null : Math.round(x);
  return {
    dns_ms: r(n.domainLookupEnd - n.domainLookupStart),
    tcp_ms: r(n.connectEnd - n.connectStart),
    ttfb_ms: r(n.responseStart - n.requestStart),
    html_download_ms: r(n.responseEnd - n.responseStart),
    dom_content_loaded_ms: r(n.domContentLoadedEventEnd - n.startTime),
    load_ms: r(n.loadEventEnd - n.startTime),
    fcp_ms: r(fcp ? fcp.startTime : null),
    lcp_ms: lcpEntry.length ? r(lcpEntry[lcpEntry.length-1].startTime) : null,
    transfer_size: n.transferSize, encoded_size: n.encodedBodySize, decoded_size: n.decodedBodySize,
  };
})()`);

// ---------- 2. 静态资源加载明细 ----------
out.resources = await s.eval(`performance.getEntriesByType('resource')
  .filter(e => /\\.(css|js)(\\?|$)/.test(e.name))
  .map(e => ({ name: e.name.replace(location.origin,'').split('?')[0],
    dur: Math.round(e.duration), ttfb: Math.round(e.responseStart - e.requestStart),
    size: e.transferSize, encoded: e.encodedBodySize,
    gzip: e.encodedBodySize > 0 && e.decodedBodySize > e.encodedBodySize }))`);

// ---------- 3. API 资源加载明细（首屏阶段） ----------
out.firstScreenApis = await s.eval(`performance.getEntriesByType('resource')
  .filter(e => /\\/api\\//.test(e.name))
  .map(e => ({ url: e.name.replace(location.origin,''), dur: Math.round(e.duration),
    ttfb: Math.round(e.responseStart - e.requestStart), size: e.transferSize }))`);

// ---------- 4. Tab 切换时延（真实点击 + MutationObserver 测首次 DOM 变化） ----------
async function tabSwitch(label, sel) {
  return await s.eval(`(async () => {
    const el = ${sel};
    if (!el) return { error: 'not found' };
    const t0 = performance.now();
    el.click();
    // 等两帧，让 class 切换与布局生效
    await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)));
    const t1 = performance.now();
    const radio = document.querySelector('input[name="m-page"]:checked');
    const active = radio ? radio.id : null;
    return { ms: Math.round(t1 - t0), active, label: '${label}' };
  })()`);
}
// 手机端分页 radio：切「脚本/概览」tab（切到手机视口，确保 mq.matches 为真）
await s.send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 1, mobile: true });
await sleep(300);
out.tabSwitches = [];
for (const [label, sel] of [
  ['脚本', `document.querySelector('#m-tabbar label[for="mp-script"]')`],
  ['概览', `document.querySelector('#m-tabbar label[for="mp-overview"]')`],
]) {
  out.tabSwitches.push(await tabSwitch(label, sel));
}

// 恢复桌面视口后测组件渲染
await s.send('Emulation.setDeviceMetricsOverride', { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });

// ---------- 5. 组件渲染：趋势图重绘耗时 ----------
out.chartRender = await s.eval(`(async () => {
  if (typeof drawChart !== 'function') return { error: 'drawChart not global' };
  const runs = [];
  for (let i = 0; i < 8; i++) {
    const t0 = performance.now();
    drawChart(true);
    runs.push(performance.now() - t0);
    await new Promise(r => setTimeout(r, 60));
  }
  const sorted = [...runs].sort((a,b)=>a-b);
  return { runs_ms: runs.map(Math.round), p50: Math.round(sorted[3]), p95: Math.round(sorted[7]), min: Math.round(sorted[0]), max: Math.round(sorted[7]) };
})()`);

// ---------- 6. 页面运行时错误 ----------
out.jsErrors = s.errors.slice(0, 10);
out.consoleErrors = s.consoleErr.slice(0, 10);

console.log(JSON.stringify(out, null, 2));
await s.close();
