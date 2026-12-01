// 极简 CDP 驱动：启动 Edge（无头），提供 eval / 真实鼠标点击 / 键盘 / 截图 / 反馈测量。
import { spawn } from 'node:child_process';
import { mkdirSync, writeFileSync } from 'node:fs';
import { setTimeout as sleep } from 'node:timers/promises';

const EDGE = 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe';

export async function launch({ port = 9333, width = 1600, height = 1000 } = {}) {
  // Edge 由沙箱外常驻进程提供（沙箱内启动会崩溃），这里每次新开一个标签页
  const page = await (await fetch(`http://127.0.0.1:${port}/json/new?about:blank`, { method: 'PUT' })).json();
  const s = new Session(page.webSocketDebuggerUrl, null);
  s.targetId = page.id; s.port = port;
  await s.open();
  await s.send('Page.enable'); await s.send('Runtime.enable'); await s.send('Network.enable');
  await s.send('Emulation.setDeviceMetricsOverride', { width, height, deviceScaleFactor: 1, mobile: false });
  return s;
}

class Session {
  constructor(url, proc) { this.url = url; this.proc = proc; this.id = 0; this.pending = new Map(); this.events = []; this.errors = []; this.consoleErr = []; this.dialogs = []; this.dialogAccept = false; }
  open() {
    return new Promise((res, rej) => {
      this.ws = new WebSocket(this.url);
      this.ws.onopen = res; this.ws.onerror = rej;
      this.ws.onmessage = (m) => {
        const d = JSON.parse(m.data);
        if (d.id && this.pending.has(d.id)) { const p = this.pending.get(d.id); this.pending.delete(d.id); d.error ? p.rej(new Error(JSON.stringify(d.error))) : p.res(d.result); return; }
        if (d.method === 'Page.javascriptDialogOpening') {
          this.dialogs.push({ type: d.params.type, msg: d.params.message, at: Date.now() });
          const accept = typeof this.dialogAccept === 'function' ? this.dialogAccept(d.params) : !!this.dialogAccept;
          this.send('Page.handleJavaScriptDialog', { accept, promptText: this.promptText || '' }).catch(() => {});
          return;
        }
        if (d.method === 'Runtime.exceptionThrown') this.errors.push(d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text);
        if (d.method === 'Runtime.consoleAPICalled' && d.params.type === 'error') this.consoleErr.push(d.params.args.map(a => a.value ?? a.description).join(' '));
      };
    });
  }
  send(method, params = {}) {
    const id = ++this.id;
    this.ws.send(JSON.stringify({ id, method, params }));
    return new Promise((res, rej) => { this.pending.set(id, { res, rej }); setTimeout(() => { if (this.pending.has(id)) { this.pending.delete(id); rej(new Error('timeout ' + method)); } }, 60000); });
  }
  async eval(expr, awaitPromise = true) {
    const r = await this.send('Runtime.evaluate', { expression: expr, awaitPromise, returnByValue: true });
    if (r.exceptionDetails) throw new Error('eval: ' + (r.exceptionDetails.exception?.description || r.exceptionDetails.text));
    return r.result.value;
  }
  async goto(url) { await this.send('Page.navigate', { url }); await sleep(300); for (let i = 0; i < 60; i++) { if (await this.eval('document.readyState') === 'complete') break; await sleep(200); } }
  // 真实鼠标点击：滚到可见 → 取中心点 → mousePressed/Released
  async click(sel, { button = 'left', clickCount = 1 } = {}) {
    const box = await this.eval(`(()=>{const e=${q(sel)};if(!e)return null;e.scrollIntoView({block:'center',inline:'center',behavior:'instant'});const r=e.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2,w:r.width,h:r.height,vis:!!(r.width&&r.height)}})()`);
    if (!box) throw new Error('not found: ' + sel);
    if (!box.vis) throw new Error('not visible: ' + sel);
    await sleep(30);
    const b2 = await this.eval(`(()=>{const e=${q(sel)};const r=e.getBoundingClientRect();return {x:r.left+r.width/2,y:r.top+r.height/2}})()`);
    await this.send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: b2.x, y: b2.y });
    await this.send('Input.dispatchMouseEvent', { type: 'mousePressed', x: b2.x, y: b2.y, button, clickCount });
    await this.send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: b2.x, y: b2.y, button, clickCount });
    return b2;
  }
  async type(text) { for (const ch of text) await this.send('Input.insertText', { text: ch }); }
  async key(key, code, vk, modifiers = 0) { await this.send('Input.dispatchKeyEvent', { type: 'keyDown', key, code, windowsVirtualKeyCode: vk, modifiers }); await this.send('Input.dispatchKeyEvent', { type: 'keyUp', key, code, windowsVirtualKeyCode: vk, modifiers }); }
  async setFiles(sel, files) {
    const doc = await this.send('DOM.getDocument', { depth: 0 });
    const n = await this.send('DOM.querySelector', { nodeId: doc.root.nodeId, selector: sel });
    await this.send('DOM.setFileInputFiles', { nodeId: n.nodeId, files });
  }
  async shot(file) { const r = await this.send('Page.captureScreenshot', { format: 'png' }); writeFileSync(file, Buffer.from(r.data, 'base64')); }
  async close() { try { await fetch(`http://127.0.0.1:${this.port}/json/close/${this.targetId}`); } catch {} try { this.ws.close(); } catch {} }
}
export const q = (sel) => sel.startsWith('js:') ? sel.slice(3) : `document.querySelector(${JSON.stringify(sel)})`;

// 注入页面的测量探针：记录 mousedown 时刻、#toast 每次变化、fetch 起止、被点元素及所在卡片的 DOM 变化
export const PROBE = `(()=>{ if (window.__P) return 'already';
  const P = window.__P = { t0: 0, log: [], fx: [] };
  const now = () => performance.now();
  document.addEventListener('pointerdown', e => { P.t0 = now(); P.target = e.target; P.card = e.target.closest('.card,section,#edit,#cmdk,.ctx,#run-confirm') || document.body; P.log = []; P.fx = []; }, true);
  const of = window.fetch;
  window.fetch = function(u, o) { const r = { url: String(u), body: o && o.body ? String(o.body).slice(0,160) : '', t: now() }; P.fx.push(r);
    return of.apply(this, arguments).then(x => { r.st = x.status; r.te = now(); return x; }, err => { r.err = String(err); r.te = now(); throw err; }); };
  const t = document.getElementById('toast');
  new MutationObserver(() => { P.log.push({ k: 'toast', t: now(), cls: t.className, txt: t.textContent }); }).observe(t, { attributes: true, childList: true, characterData: true, subtree: true });
  new MutationObserver(ms => { for (const m of ms) { if (!P.card || !P.card.contains(m.target)) continue;
      if (m.target.id === 'sch-hint' || (m.target.closest && m.target.closest('.fan-read,.fan-rows,.fan-collect,#chart,.gbar,.clock,.bar'))) continue;
      P.log.push({ k: 'dom', t: now(), what: m.type + ':' + (m.attributeName || '') + ':' + (m.target.id || m.target.className || m.target.nodeName) }); } })
    .observe(document.body, { attributes: true, childList: true, characterData: true, subtree: true, attributeOldValue: false });
  return 'ok'; })()`;

// 汇总一次交互的反馈数据（毫秒，相对 pointerdown）
export const SUMMARY = `(()=>{ const P = window.__P; const t0 = P.t0; const r = x => x == null ? null : Math.round(x - t0);
  const firstDom = P.log.find(l => l.k === 'dom'); const firstToast = P.log.find(l => l.k === 'toast' && /show/.test(l.cls));
  const toasts = []; let last = '';
  for (const l of P.log) if (l.k === 'toast' && /show/.test(l.cls) && (l.cls + '|' + l.txt) !== last) { last = l.cls + '|' + l.txt; toasts.push({ t: r(l.t), cls: l.cls.replace('toast show','').trim() || 'busy', txt: l.txt }); }
  const fb = [firstDom && firstDom.t, firstToast && firstToast.t].filter(x => x != null);
  return { firstFeedback: fb.length ? r(Math.min(...fb)) : null, firstDom: firstDom ? { t: r(firstDom.t), what: firstDom.what } : null,
    toasts, fetch: P.fx.filter(f => !/\\/api\\/(sensor)/.test(f.url)).map(f => ({ url: f.url.replace(location.origin,''), body: f.body, t: r(f.t), dur: f.te ? Math.round(f.te - f.t) : null, st: f.st, err: f.err })),
    toastNow: document.getElementById('toast').className + ' | ' + document.getElementById('toast').textContent }; })()`;
