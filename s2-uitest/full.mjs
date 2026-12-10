// 全量真机按钮测试：逐个真实点击 → 采集反馈时延 / 提示 / 请求 / 设备状态 → 自动判定
import { launch, PROBE, SUMMARY } from './cdp.mjs';
import { setTimeout as sleep } from 'node:timers/promises';
import { writeFileSync, mkdirSync } from 'node:fs';

const BASE = (process.env.S2_BASE_URL || process.argv[2] || 'http://127.0.0.1:18899').replace(/\/+$/, '');
const OUT = process.argv[3] || 'F:\\VideDev\\s2-uitest\\out-full';
const PWD = process.env.S2PWD || '';
mkdirSync(OUT, { recursive: true });
const s = await launch();
const R = [];
let shotN = 0;
const JARGON = /s2hw-daemon|每拍|restore\b|orange\b|wakealarm|\bauto\b|privroot|NameError|Traceback/;

async function load() {
  await s.goto(BASE + '/?t=' + Date.now());
  await sleep(2500);
  await s.eval(PROBE);
}
async function state() { return s.eval(`fetch('/api/state').then(r=>r.json()).then(j=>j.data||j)`); }
async function resetProbe() { await s.eval(`window.__P && (window.__P.log=[], window.__P.fx=[])`); }
const shot = async (n) => s.shot(`${OUT}\\${String(++shotN).padStart(2, '0')}-${n}.png`);

/* 一个测试步骤
   sel: 点击目标（js: 前缀可写表达式）；或 act: 自定义动作
   expect: { toast: RegExp|null(=不应弹提示), cls: 'ok'|'err'|'info', maxFirst, fetches(写请求数), check: async()=>[ok,msg] } */
async function step(name, { sel, act, wait = 1500, expect = {}, dialog = false, button = 'left', before } = {}) {
  s.dialogAccept = dialog; s.dialogs.length = 0; s.errors.length = 0;
  if (before) await before();
  await resetProbe();
  const errs = [];
  try {
    if (act) await act(); else await s.click(sel, { button });
  } catch (e) { R.push({ name, pass: false, problems: ['无法操作: ' + e.message] }); console.log('✗', name, e.message); return null; }
  await sleep(wait);
  const m = await s.eval(SUMMARY);
  const writes = m.fetch.filter(f => f.body || /script\/get/.test(f.url));
  const last = m.toasts[m.toasts.length - 1];
  if (expect.maxFirst !== undefined && (m.firstFeedback == null || m.firstFeedback > expect.maxFirst))
    errs.push(`首次反馈 ${m.firstFeedback}ms > ${expect.maxFirst}ms`);
  if (expect.toast === null) { if (m.toasts.length) errs.push('不应弹提示却弹了: ' + m.toasts.map(t => t.txt).join(' / ')); }
  else if (expect.toast) {
    if (!last) errs.push('没有结果提示');
    else {
      if (!expect.toast.test(last.txt)) errs.push(`提示文字不符: 「${last.txt}」 期望 ${expect.toast}`);
      if (expect.cls && last.cls !== expect.cls) errs.push(`提示类型 ${last.cls} ≠ ${expect.cls}`);
      if (JARGON.test(last.txt)) errs.push('提示含内部术语: ' + last.txt);
    }
  }
  const busyFlash = m.toasts.filter(t => t.cls === 'busy');
  if (busyFlash.length && last && last.cls !== 'busy' && last.t - busyFlash[0].t < 120) errs.push(`"正在…"提示一闪即逝（${last.t - busyFlash[0].t}ms）`);
  if (expect.fetches !== undefined && writes.length !== expect.fetches) errs.push(`写请求 ${writes.length} 次 ≠ ${expect.fetches}`);
  if (expect.dialog && !s.dialogs.length) errs.push('应弹确认框却没有');
  if (s.errors.length) errs.push('页面异常: ' + s.errors.join(' | '));
  if (expect.check) { try { const [ok, msg] = await expect.check(m); if (!ok) errs.push('状态核对失败: ' + msg); } catch (e) { errs.push('状态核对异常: ' + e.message); } }
  const rec = { name, pass: !errs.length, problems: errs, first: m.firstFeedback, toasts: m.toasts.map(t => `${t.t}ms[${t.cls}] ${t.txt}`), writes: writes.map(f => `${f.url.split('?')[0]} ${f.t}+${f.dur}ms ${f.st || f.err}`), dialogs: s.dialogs.map(d => d.msg.split('\n')[0]) };
  R.push(rec);
  console.log(`${rec.pass ? '✓' : '✗'} ${name} | 首反馈 ${m.firstFeedback}ms | ${rec.toasts.join(' → ') || '无提示'} | 写请求 ${writes.length}${errs.length ? '\n     ⚠ ' + errs.join('\n     ⚠ ') : ''}`);
  return m;
}
const press = (sel) => s.eval(`(()=>{const e=${sel.startsWith('js:') ? sel.slice(3) : 'document.querySelector(' + JSON.stringify(sel) + ')'};return e&&e.getAttribute('aria-pressed')})()`);
const confState = async (path) => { const st = await state(); return path.split('.').reduce((o, k) => o && o[k], st); };

await load();
await shot('load');
const orig = await state();
const origPower = orig.conf.led_override.power, origSata = orig.conf.led_override.sata;
console.log('初始: power=', origPower, 'sata=', origSata, 'fan=', orig.conf.fan.TEMP_PROFILE, 'beep=', JSON.stringify(orig.conf.beep), 'sched=', JSON.stringify(orig.conf.power_schedule));

/* ---------- 灯光 ---------- */
const pSeg = (v) => `.ovr-seg[data-for=p-ovr] button[data-v=${v}]`, dSeg = (v) => `.ovr-seg[data-for=d-ovr] button[data-v=${v}]`;
const pCur = await s.eval(`document.getElementById('p-ovr').value`);
await step('电源灯-点当前已选项', { sel: pSeg(pCur), expect: { toast: /已经是/, cls: 'info', maxFirst: 30, fetches: 0 } });
for (const v of ['auto', 'off', 'restore']) {
  if (v === pCur) continue;
  await step(`电源灯→${v}`, { sel: pSeg(v), expect: { toast: /^电源灯：/, cls: 'ok', maxFirst: 30, fetches: 1,
    check: async () => { await sleep(300); const c = await confState('conf.led_override.power'); const pr = await press(pSeg(v)); return [c === v && pr === 'true', `设备=${c} 按钮=${pr}`]; } } });
}
await step('硬盘灯→休眠橙', { sel: dSeg('orange'), expect: { toast: /^硬盘灯：休眠/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => [(await confState('conf.led_override.sata')) === 'orange', 'sata'] } });
await step('硬盘灯→关灯', { sel: dSeg('off'), expect: { toast: /^硬盘灯：关灯/, cls: 'ok', maxFirst: 30, fetches: 1 } });
await step('硬盘灯→系统', { sel: dSeg('restore'), expect: { toast: /^硬盘灯：系统/, cls: 'ok', maxFirst: 30, fetches: 1 } });
/* 连点竞态：同一分段组 0ms 内连点两个选项，只应发出 1 个请求，第二下被吞 */
await step('电源灯-先切到系统', { sel: pSeg('restore'), wait: 1000, expect: { cls: 'ok' } });
/* 同一帧内连点两下（比任何网络往返都快），第二下必须被吞掉 */
const dblClick = (a, b) => s.eval(`(()=>{const q=(x)=>${'x.startsWith("js:")?eval(x.slice(3)):document.querySelector(x)'};const A=q(${JSON.stringify(a)}),B=q(${JSON.stringify(b)});
  A.dispatchEvent(new PointerEvent('pointerdown',{bubbles:true})); A.click(); B.click(); })()`);
await step('电源灯-极速连点(防竞态)', { act: () => dblClick(pSeg('off'), pSeg('auto')), wait: 1500,
  expect: { toast: /^电源灯：关灯/, cls: 'ok', fetches: 1,
    check: async () => { const c = await confState('conf.led_override.power'); const pr = await press(pSeg('off')); return [c === 'off' && pr === 'true', `设备=${c} 按钮off=${pr}`]; } } });
await step('电源灯→还原初始', { sel: pSeg(origPower === 'off' ? 'restore' : origPower), wait: 1200, expect: { cls: 'ok' } });

/* ---------- 风扇 ---------- */
const fanBtn = (p) => `#ov-fan-mode button[data-profile=${p}]`;
const curProf = await s.eval(`fanProfile`);
if (curProf !== 'quiet') await step('风扇→静音(准备)', { sel: fanBtn('quiet'), expect: { cls: 'ok' } });
await step('风扇-点当前档位', { sel: fanBtn('quiet'), expect: { toast: /已经是静音/, cls: 'info', fetches: 0 } });
await step('风扇→性能', { sel: fanBtn('performance'), expect: { toast: /风扇已切到性能曲线/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => [(await confState('conf.fan.TEMP_PROFILE')) === 'performance', 'fan'] } });
await step('风扇-极速连点(防竞态)', { act: () => dblClick(fanBtn('quiet'), fanBtn('performance')), wait: 1500,
  expect: { fetches: 1, check: async () => { const c = await confState('conf.fan.TEMP_PROFILE'); const ui = await s.eval('fanProfile'); return [c === ui, `设备=${c} 界面=${ui}`]; } } });
await step('风扇→静音', { sel: fanBtn('quiet'), before: async () => { await sleep(300); }, expect: { cls: 'ok', maxFirst: 30 } });
await step('风扇→自定义(翻面)', { sel: fanBtn('custom'), wait: 900, expect: { toast: null, fetches: 0,
  check: async () => [await s.eval(`document.getElementById('ov-fan').classList.contains('flipped')||document.querySelector('#ov-fan .flip-inner')&&getComputedStyle(document.querySelector('#ov-fan .flip-inner')).transform!=='none'`), '翻面'] } });
await step('曲线-改一个锚点(未保存标记)', { act: async () => { await s.eval(`(()=>{const i=document.querySelector('tr[data-curve=hdd] input[data-k=t2]');i.value=47;i.dispatchEvent(new Event('input',{bubbles:true}));})()`); }, wait: 400,
  expect: { toast: null, fetches: 0, check: async () => [await s.eval(`document.getElementById('curve-save').classList.contains('is-dirty')`), '保存按钮未亮未保存标记'] } });
await step('曲线-返回(提醒未保存)', { sel: '#curve-back', wait: 900, expect: { toast: /还没保存/, cls: 'info', fetches: 0 } });
await step('风扇→自定义(再翻面)', { sel: fanBtn('custom'), wait: 900, expect: { toast: null } });
await step('曲线-恢复默认', { sel: '#curve-reset', wait: 600, expect: { toast: /出厂曲线/, cls: 'info', fetches: 0 } });
await step('曲线-保存并生效', { sel: '#curve-save', wait: 1500, expect: { toast: /曲线已保存/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => [!(await s.eval(`document.getElementById('curve-save').classList.contains('is-dirty')`)), '保存后未保存标记仍在'] } });
await step('风扇→自定义(测试用)', { sel: fanBtn('custom'), wait: 900 });
await step('风扇-全速测试5秒', { sel: '#fan-fulltest', wait: 1200, expect: { toast: /全速 5 秒/, cls: 'ok', maxFirst: 30 } });
await shot('fulltest-running');
await step('全速测试中再点(应被拦)', { sel: '#fan-fulltest', wait: 300, expect: { fetches: 0 } });
await sleep(5200);
await step('全速测试结束(自动恢复)', { act: async () => {}, wait: 100, before: async () => {}, expect: {} });
R[R.length - 1].toasts = (await s.eval(`document.getElementById('toast').textContent`)) ? [await s.eval(`document.getElementById('toast').textContent`)] : [];
console.log('   全速测试结束时提示：', R[R.length - 1].toasts);
await step('曲线-返回', { sel: '#curve-back', wait: 700 });

/* ---------- 蜂鸣器 ---------- */
const ms0 = await s.eval(`savedBeepMs`);
await step('蜂鸣器-拖动时长(未保存标记)', { act: async () => { await s.eval(`(()=>{const e=document.getElementById('b-ms');e.value=${ms0 === 200 ? 210 : 200};e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));})()`); }, wait: 300,
  expect: { toast: null, fetches: 0, check: async () => [await s.eval(`document.getElementById('b-save').classList.contains('is-dirty')`), '应用按钮未亮标记'] } });
await step('蜂鸣器-试听', { sel: '#b-test', wait: 1500, expect: { toast: /^已鸣叫 \d+ ms$/, cls: 'ok', maxFirst: 30, fetches: 1 } });
await step('蜂鸣器-应用', { sel: '#b-save', wait: 1500, expect: { toast: /^已保存：开关机提示音/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => [!(await s.eval(`document.getElementById('b-save').classList.contains('is-dirty')`)) && String(await confState('conf.beep.beep_ms')) === String(await s.eval(`document.getElementById('b-ms').value`)), '保存后标记/设备值'] } });
const en0 = await s.eval(`document.getElementById('b-enable').checked`);
await step('开关机提示音-拨动即保存', { sel: 'js:document.querySelector("#b-enable").closest("label")', wait: 1500, expect: { toast: en0 ? /已关闭/ : /已开启/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => { const st = await state(); const b = st.conf.beep; const v = String(b.BEEP_PROMPT ?? b.BEEP_BOOT ?? 1) !== '0'; return [v === !en0, `设备=${v}`]; } } });
await step('开关机提示音-拨回', { sel: 'js:document.querySelector("#b-enable").closest("label")', wait: 1500, expect: { toast: en0 ? /已开启/ : /已关闭/, cls: 'ok', fetches: 1 } });
const ps0 = await s.eval(`document.getElementById('b-persist').checked`);
await step('固定声光效果-拨动', { sel: 'js:document.querySelector("#b-persist").closest("label")', wait: 1500, expect: { toast: ps0 ? /取消固定/ : /已固定/, cls: 'ok', maxFirst: 30, fetches: 1 } });
await step('固定声光效果-拨回', { sel: 'js:document.querySelector("#b-persist").closest("label")', wait: 1500, expect: { toast: ps0 ? /已固定/ : /取消固定/, cls: 'ok', fetches: 1 } });
await step('蜂鸣器-时长还原', { act: async () => { await s.eval(`(()=>{const e=document.getElementById('b-ms');e.value=${ms0};e.dispatchEvent(new Event('input',{bubbles:true}));})()`); await s.click('#b-save'); }, wait: 1500, expect: { cls: 'ok' } });

/* ---------- 定时开关机 ---------- */
const sc0 = orig.conf.power_schedule;
const setTime = (id, v) => s.eval(`(()=>{const e=document.getElementById('${id}');e.focus();e.value='${v}';e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));})()`);
await step('定时-关着改关机时间(静默不生效)', { act: () => setTime('sch-shutdown', '03:00'), wait: 1500, expect: { toast: null, fetches: 1,
  check: async () => { const p = await confState('conf.power_schedule'); return [p.shutdown_time === '03:00' && p.enabled !== '1', JSON.stringify(p)]; } } });
await step('定时-关着改开机时间(静默不生效)', { act: () => setTime('sch-boot', '03:05'), wait: 1500, expect: { toast: null, fetches: 1 } });
await sleep(1500);
await step('定时-打开开关(生效+提醒)', { sel: 'js:document.querySelector("#sch-enable").closest("label")', wait: 3000, expect: { toast: /定时开关机已开启：每天 03:00 关机，03:05 开机/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => { const p = await confState('conf.power_schedule'); const sw = await s.eval(`document.getElementById('sch-enable').checked`); return [p.enabled === '1' && sw, JSON.stringify(p)]; } } });
await shot('schedule-on');
await step('定时-开着改时间(静默同步)', { act: () => setTime('sch-shutdown', '03:10'), wait: 3000, expect: { toast: null, fetches: 1,
  check: async () => { const p = await confState('conf.power_schedule'); return [p.shutdown_time === '03:10' && p.enabled === '1', JSON.stringify(p)]; } } });
await step('定时-关闭开关(提醒)', { sel: 'js:document.querySelector("#sch-enable").closest("label")', wait: 2000, expect: { toast: /定时开关机已关闭/, cls: 'ok', maxFirst: 30, fetches: 1,
  check: async () => [(await confState('conf.power_schedule.enabled')) !== '1', 'enabled'] } });
await step('定时-还原原时间', { act: async () => { await setTime('sch-shutdown', sc0.shutdown_time || ''); await sleep(600); await setTime('sch-boot', sc0.boot_time || ''); }, wait: 3000, expect: { toast: null,
  check: async () => { const p = await confState('conf.power_schedule'); return [p.shutdown_time === sc0.shutdown_time && p.boot_time === sc0.boot_time && p.enabled !== '1', JSON.stringify(p)]; } } });
/* 处理中再改：串行化，不并发、不丢改动 */
await step('定时-开着连续快改两次时间(串行化)', { act: async () => {
    await s.click('js:document.querySelector("#sch-enable").closest("label")'); await sleep(400);
    await setTime('sch-shutdown', '04:00'); await sleep(300); await setTime('sch-shutdown', '04:10'); }, wait: 6000,
  expect: { check: async () => { const p = await confState('conf.power_schedule'); const st = await s.eval(`fetch('/api/hw',{method:'POST',body:JSON.stringify({op:'status',params:{}})}).then(r=>r.json()).then(j=>j)`); return [p.shutdown_time === '04:10' && p.enabled === '1', JSON.stringify(p)]; } } });
await step('定时-关闭并还原', { act: async () => { await s.click('js:document.querySelector("#sch-enable").closest("label")'); await sleep(2500);
    await setTime('sch-shutdown', sc0.shutdown_time || ''); await sleep(1500); }, wait: 2500,
  expect: { check: async () => { const p = await confState('conf.power_schedule'); return [p.enabled !== '1' && p.shutdown_time === sc0.shutdown_time, JSON.stringify(p)]; } } });

/* ---------- 纯界面控件 ---------- */
for (let i = 0; i < 3; i++) await step('主题切换 ' + (i + 1), { sel: '#btn-theme', wait: 500, expect: { toast: /主题已切换/, cls: 'ok', maxFirst: 30 } });
await step('日志-历史页', { sel: '#term-tabs button[data-tab=history]', wait: 400, expect: { toast: null } });
await step('日志-清空历史', { sel: '#hist-clear', wait: 500, dialog: false, expect: {
  check: async () => [s.dialogs.length > 0 || /空/.test(await s.eval(`document.getElementById('toast').textContent`)), '既没确认框也没空状态提示'] } });
await step('日志-实时页', { sel: '#term-tabs button[data-tab=live]', wait: 400, expect: { toast: null } });
await step('回收站-展开', { sel: '#trash-hd', wait: 800, expect: { toast: null } });
await step('回收站-全部还原(空)', { sel: '#trash-rest-all', wait: 600, expect: { toast: /回收站是空的/, cls: 'info' } });
await step('回收站-全部清空(空)', { sel: '#trash-del-all', wait: 600, expect: { toast: /回收站是空的/, cls: 'info' } });
await step('回收站-收起', { sel: '#trash-hd', wait: 500 });
await step('模块卡-详情展开', { sel: '#patches details.pc-detail summary', wait: 400, expect: { toast: null } });
await step('模块卡-删除记录(弹框取消)', { sel: '#patches button[data-act=heal_del]', wait: 600, dialog: false, expect: { dialog: true, fetches: 0 } });
await step('清空窗口', { sel: '#term-clear', wait: 500, expect: { toast: /已清空/, cls: 'ok' } });

/* ---------- 命令面板 ---------- */
await step('命令面板-打开(Ctrl+K)', { act: () => s.key('k', 'KeyK', 75, 2), wait: 400, expect: { check: async () => [await s.eval(`document.getElementById('cmdk').classList.contains('on')`), '未打开'] } });
await step('命令面板-关灯', { act: async () => { await s.type('关灯'); await sleep(150); await s.key('Enter', 'Enter', 13); }, wait: 1500,
  expect: { toast: /^电源灯：关灯$/, cls: 'ok', fetches: 1, check: async () => [(await confState('conf.led_override.power')) === 'off', 'power'] } });
await step('命令面板-开灯', { act: async () => { await s.key('k', 'KeyK', 75, 2); await sleep(200); await s.type('开灯'); await sleep(150); await s.key('Enter', 'Enter', 13); }, wait: 1500,
  expect: { toast: /^电源灯：系统$/, cls: 'ok', fetches: 1 } });

/* ---------- 脚本：内置脚本运行 / 防重复运行 / 终止 ---------- */
const runBtn = (n) => `js:[...document.querySelectorAll('#scripts .script-item')].find(r=>r.dataset.name&&r.dataset.name.startsWith('${n}')).querySelector('.act-run')`;
const viewBtn = (n) => `js:[...document.querySelectorAll('#scripts .script-item')].find(r=>r.dataset.name&&r.dataset.name.startsWith('${n}')).querySelector('.act-view')`;
await step('查看内置脚本', { sel: viewBtn('00-'), wait: 900, expect: { check: async () => [await s.eval(`document.getElementById('edit').classList.contains('open')`), '弹窗未打开'] } });
await step('查看-复制', { sel: '#edit-copy', wait: 600, expect: { toast: /复制/ } });
await step('查看-关闭', { sel: '#edit .btns .cancel', wait: 400, expect: { check: async () => [!(await s.eval(`document.getElementById('edit').classList.contains('open')`)), '弹窗未关闭'] } });
const idle = async () => { for (let i = 0; i < 60; i++) { if (!(await s.eval('!!curJob || !!scriptStarting'))) return; await sleep(500); } };
await step('启动中立刻点另一个脚本(防双开)', { act: () => dblClick(runBtn('00-'), runBtn('10-')), wait: 1500,
  expect: { toast: /正在启动|已开始运行 00-/, check: async () => { const starts = (await s.eval(SUMMARY)).fetch.filter(f => /script\/start/.test(f.url)).length; return [starts === 1, `start 请求 ${starts} 次`]; } } });
await idle(); await sleep(1200);
await step('运行内置 00-硬件自检', { sel: runBtn('00-'), wait: 900, expect: { maxFirst: 30,
  check: async (m) => [m.toasts.some(t => /^已开始运行 00-/.test(t.txt) && t.cls === 'ok'), '没有「已开始运行」提示：' + m.toasts.map(t => t.txt).join(' / ')] } });
await shot('script-running');
await idle();
await step('等待结束提示', { act: async () => {}, wait: 50 });
console.log('   结束提示：', await s.eval(`document.getElementById('toast').textContent`));
await sleep(1200);
await step('运行内置 10-收集诊断', { sel: runBtn('10-'), wait: 600, expect: { toast: /已开始运行 10-/, cls: 'ok' } });
await step('终止内置脚本', { sel: '#term-kill', wait: 1200, dialog: true, expect: { toast: /已终止|结束/, dialog: true,
  check: async () => [!(await s.eval('!!curJob')), '仍在运行'] } });
for (let i = 0; i < 20 && await s.eval('!!curJob'); i++) await sleep(500);

/* ---------- 上传 / 编辑 / 外来脚本(需开窗) / 终止 / 删除 ---------- */
writeFileSync(OUT + '\\uitest.sh', '#!/bin/bash\necho "ui test start"\nfor i in $(seq 1 60); do echo tick $i; sleep 1; done\n');
await step('上传 uitest.sh', { act: () => s.setFiles('#file', [OUT + '\\uitest.sh']), wait: 1800, expect: { toast: /uitest\.sh/, cls: 'ok', fetches: 1,
  check: async () => [await s.eval(`!![...document.querySelectorAll('#scripts .script-item')].find(r=>r.dataset.name==='uitest.sh')`), '列表里没有'] } });
await step('右键菜单-外来脚本', { sel: 'js:[...document.querySelectorAll("#scripts .script-item")].find(r=>r.dataset.name==="uitest.sh").querySelector(".si-top>button")', button: 'right', wait: 400,
  expect: { check: async () => [await s.eval(`getComputedStyle(document.getElementById('ctxmenu')).display==='block'`), '菜单未出现'] } });
await s.eval(`fetch('/api/auth/drop',{method:'POST',body:'{}'})`); await sleep(400);
await step('菜单-编辑(窗口关:引导开窗)', { sel: 'js:[...document.querySelectorAll("#ctxmenu button")].find(b=>/编辑/.test(b.textContent))', wait: 900, expect: { toast: /先开窗/, cls: 'info' } });
await step('运行外来脚本(窗口关:引导开窗)', { sel: runBtn('uitest'), wait: 1200, expect: { toast: /先开窗/, cls: 'info',
  check: async () => [await s.eval(`document.activeElement && document.activeElement.id==='s2auth-p'`), '焦点没放到密码框'] } });
await step('输错密码', { act: async () => { await s.click('#s2auth-p'); await s.type('wrong-pass-123'); await s.key('Enter', 'Enter', 13); }, wait: 7000, expect: { toast: /^密码不对，请输入这台设备的系统账号密码$/, cls: 'err', maxFirst: 30 } });
if (PWD) {
  await step('输对管理员密码(自动续跑)', { act: async () => { await s.click('#s2auth-p'); await s.type(PWD); await s.key('Enter', 'Enter', 13); }, wait: 4500, expect: { toast: /已开始运行 uitest/, cls: 'ok',
    check: async () => [await s.eval('!!curJob'), '密码通过后未自动运行'] } });
  await shot('external-running');
  await step('运行中再点另一个脚本(应提示)', { sel: runBtn('00-'), wait: 500, expect: { toast: /已有脚本在运行/, cls: 'err', fetches: 0 } });
  await step('终止外来脚本(修复点)', { sel: '#term-kill', wait: 1500, dialog: true, expect: { toast: /^脚本已终止$/, cls: 'ok', dialog: true,
    check: async () => { await sleep(800); const st = await s.eval(`fetch('/api/script/gate').then(r=>r.json()).then(j=>j.data.log_tail.slice(-3).join('\\n'))`); return [!(await s.eval('!!curJob')), '仍在运行 ' + st]; } } });
  await step('右键菜单-外来脚本(开窗后)', { sel: 'js:[...document.querySelectorAll("#scripts .script-item")].find(r=>r.dataset.name==="uitest.sh").querySelector(".si-top>button")', button: 'right', wait: 400 });
  await step('菜单-编辑', { sel: 'js:[...document.querySelectorAll("#ctxmenu button")].find(b=>/编辑/.test(b.textContent))', wait: 900, expect: { check: async () => [await s.eval(`document.getElementById('edit').classList.contains('open')&&!document.getElementById('edit-ta').readOnly`), '编辑框'] } });
  await step('编辑-保存', { before: () => s.eval(`document.getElementById('edit-ta').value+='# edited\\n'`), sel: '#edit-save', wait: 1500, expect: { toast: /已保存 uitest\.sh/, cls: 'ok', maxFirst: 30, fetches: 1 } });
  await step('退出权限', { sel: '#s2auth-b', wait: 1200, expect: { toast: /收回|关闭/, cls: 'ok', maxFirst: 30 } });
}
await step('菜单-删除 uitest.sh', { act: async () => {
    await s.click('js:[...document.querySelectorAll("#scripts .script-item")].find(r=>r.dataset.name==="uitest.sh").querySelector(".si-top>button")', { button: 'right' });
    await sleep(300); await s.click('js:[...document.querySelectorAll("#ctxmenu button")].find(b=>/删除/.test(b.textContent))'); }, dialog: true, wait: 1500,
  expect: { toast: /已删除/, cls: 'ok', dialog: true, check: async () => [!(await s.eval(`!![...document.querySelectorAll('#scripts .script-item')].find(r=>r.dataset.name==='uitest.sh')`)), '仍在列表'] } });

/* ---------- 一键推荐 / 全部恢复 ---------- */
await step('一键推荐', { sel: '#ovw-recommend', wait: 2000, expect: { toast: /^已应用推荐设置$/, cls: 'ok', maxFirst: 30, fetches: 1 } });
await step('全部恢复系统', { sel: '#ovw-restore', wait: 8000, expect: { toast: /^已全部恢复为系统默认$/, cls: 'ok', maxFirst: 30, fetches: 1 } });

/* ---------- 端口：改动标记 / 非法值 / 原端口重启 ---------- */
await step('端口-改值(未保存标记)', { act: () => s.eval(`(()=>{const e=document.getElementById('port-v');e.value='18898';e.dispatchEvent(new Event('input',{bubbles:true}));})()`), wait: 300,
  expect: { toast: null, check: async () => [await s.eval(`document.getElementById('port-save').classList.contains('is-dirty')`), '无标记'] } });
await step('端口-非法值', { before: () => s.eval(`document.getElementById('port-v').value='70000'`), sel: '#port-save', wait: 600, expect: { toast: /1–65535/, cls: 'err', fetches: 0 } });
await step('端口-取消确认', { before: () => s.eval(`(()=>{const e=document.getElementById('port-v');e.value=location.port;e.dispatchEvent(new Event('input',{bubbles:true}));})()`), sel: '#port-save', wait: 500, dialog: false, expect: { dialog: true, fetches: 0 } });
const tRestart = Date.now();
await step('端口-原端口重启', { sel: '#port-save', dialog: true, wait: 1500, expect: { dialog: true, fetches: 1 } });
await shot('restarting');
let reloaded = false;
for (let i = 0; i < 60; i++) { await sleep(500); try { if (await s.eval(`!window.__P`)) { reloaded = true; break; } } catch {} }
console.log(`   重启并自动跳回耗时 ${Date.now() - tRestart}ms，页面已重新加载=${reloaded}`);
R.push({ name: '端口-重启后自动跳回', pass: reloaded, problems: reloaded ? [] : ['30s 内未自动跳回'], first: null, toasts: [`${Date.now() - tRestart}ms`] });

writeFileSync(OUT + '\\results.json', JSON.stringify(R, null, 1));
const fail = R.filter(r => !r.pass);
console.log(`\n==== 共 ${R.length} 步，通过 ${R.length - fail.length}，失败 ${fail.length} ====`);
fail.forEach(f => console.log('✗', f.name, '\n   ', f.problems.join('\n    ')));
await s.close();
